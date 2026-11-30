"""Daily orchestrator. PRD 4, 5.10.

Run by hand, or by the Claude desktop scheduled task through
scripts/run_daily.sh (which skips if today's edition was already sent):

  1. Drain the Telegram inbox (telegram_bot.py) -> update preferences/queue
  2. Ingest RSS candidates per category (ingest.py)
  3. Apply exclusions (preferences.py) — as a keyword filter here, and
     again as a ban list inside the ranking prompt (rank.py), which is
     what catches a banned topic that never names itself
  4. Cluster + rank World/AI (cluster.py), rank Chile directly (rank.py),
     checking each against the backlog (backlog.py, inside rank.py)
  5. Pull up to 5 read-later items (read_later.py) — read-only; they are
     stamped as delivered after the send, never before
  6. Fetch and embed full text for everything selected (fetch.py); a
     read-later item that's a YouTube link gets its transcript summarized
     instead (youtube.py) — there's no article text to extract from a video
  7. Build the EPUB (epub_builder.py)
  8. Send it (deliver.py)
  9. Record what was sent (backlog.py)

The edition must go out every day it runs, even in a degraded state — if a
source or fetch fails, that failure becomes a status line at the top of the
EPUB (e.g. "3 of 5 world sources failed"), not a skipped send. Silence is
the one unacceptable outcome. Failures are also logged locally.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from dotenv import load_dotenv

import backlog
import background
import cluster
import deliver
import epub_builder
import fetch
import ingest
import llm
import preferences
import read_later
import rank
import storylines
import telegram_bot
import text_utils
import youtube

# How many pre-ranked clusters get handed to the model per category — the
# model does the final selection of 3, this just bounds the prompt size.
CLUSTERS_TO_MODEL = 15

# Length of the TL;DR shown in front of a read-later item's full text.
READ_LATER_TLDR_CHARS = 300


def _log(message: str) -> None:
    logging.info(message)


def _rank_clustered_category(category: str, candidates: list[dict], language: str, failures: list[str], exclusions: list[str]) -> list[dict]:
    if not candidates:
        failures.append(f"{category}: no candidates (all sources failed)")
        return []
    clusters = cluster.rank_clusters(cluster.cluster_by_similarity(candidates))
    top_clusters = clusters[:CLUSTERS_TO_MODEL]
    reps = [c[0] for c in top_clusters]
    source_counts = {c[0]["title"]: len({item["source"] for item in c}) for c in top_clusters}
    try:
        return rank.select_top_three(reps, preferences.load_preferences(), category, language, source_counts, exclusions)
    except Exception as e:
        failures.append(f"{category}: ranking failed ({e})")
        return []


def _rank_flat_category(category: str, candidates: list[dict], language: str, failures: list[str], exclusions: list[str]) -> list[dict]:
    if not candidates:
        failures.append(f"{category}: no candidates (all sources failed)")
        return []
    try:
        return rank.select_top_three(candidates, preferences.load_preferences(), category, language, None, exclusions)
    except Exception as e:
        failures.append(f"{category}: ranking failed ({e})")
        return []


def _exclude(label: str, raw: list[dict], exclusions: list[str], failures: list[str]) -> list[dict]:
    """Both exclusion layers for one category: keyword filter, then the
    model-labelled pass for banned topics that never name themselves.

    The semantic pass failing keeps the candidates rather than dropping
    them, and says so on the status line. A banned story slipping into one
    edition is a bad edition; a category emptied because Ollama was down is
    a broken one, and silence is the one unacceptable outcome (PRD 5.10).
    """
    candidates = preferences.apply_exclusions(raw, exclusions)
    if not exclusions:
        return candidates
    try:
        kept = preferences.apply_semantic_exclusions(candidates, exclusions)
        dropped = len(candidates) - len(kept)
        _log(f"{label}: exclusions dropped {len(raw) - len(candidates)} by keyword, {dropped} by topic")
        return kept
    except Exception as e:
        failures.append(f"{label}: topic exclusion check failed, keyword filter only ({e})")
        return candidates


def _embed(selected: list[dict], failures: list[str], label: str) -> list[dict]:
    """Fetch full text for each selected item, same fallback chain as read-later."""
    items = []
    for entry in selected:
        try:
            result = fetch.fetch_article_text(entry["url"], entry["summary"])
        except Exception as e:
            failures.append(f"{label}: fetch failed for '{entry['title'][:40]}' ({e})")
            result = {"text": entry["summary"], "truncated": False, "full_text_available": False}
        items.append({
            "title": entry["title"],
            "url": entry["url"],
            "summary": entry["summary"],
            "text": result["text"],
            "source": entry.get("source", ""),
            "source_count": entry.get("source_count", 1),
            "is_update": bool(entry.get("is_update")),
        })
    return items


_SUMMARY_PROMPT = """Summarize this article for someone reading on a Kindle. \
They asked for a summary, not the full text. Write plain paragraphs, about \
300 to 500 words, in the article's own language. Keep the key facts, numbers \
and the author's main argument. No preamble, no headings.

Title: {title}

{text}"""


def _summarize_article(title: str, text: str) -> str | None:
    """A reading summary of the whole article, or None if the model fails
    (the caller then keeps the full text)."""
    try:
        out = llm.generate(
            _SUMMARY_PROMPT.format(title=title, text=text),
            options={"num_ctx": 32768},
            timeout=300,
            heavy=True,
        ).strip()
    except Exception as e:
        _log(f"Read Later summary failed for '{title}': {e}")
        return None
    return out or None


def _embed_read_later(queued: list[dict], failures: list[str]) -> list[dict]:
    items = []
    for entry in queued:
        title = entry["text"][:80] or entry["url"] or "(untitled)"
        text = entry["text"]
        summary = entry["text"][:READ_LATER_TLDR_CHARS]
        if entry["url"] and youtube.is_youtube_url(entry["url"]):
            try:
                result = youtube.fetch_video_summary(entry["url"], entry["text"])
                title = result["title"] or title
                text = result["text"]
                summary = result["summary"]
            except Exception as e:
                failures.append(f"Read Later: video summary failed for '{title}' ({e})")
        elif entry["url"]:
            try:
                result = fetch.fetch_article_text(entry["url"], entry["text"], truncate=False)
                text = result["text"]
                title = result.get("title") or title
                if entry.get("mode") == "summary" and result["full_text_available"]:
                    text = _summarize_article(title, text) or text
                # Whole sentences off the top of the article, rather than a cut
                # at character 200 that lands mid-word on the TL;DR page.
                summary = text_utils.lead_sentences(text, READ_LATER_TLDR_CHARS) or summary
            except Exception as e:
                failures.append(f"Read Later: fetch failed for '{title}' ({e})")
        items.append({"title": title, "url": entry["url"], "summary": summary, "text": text})
    return items


def run(dry_run: bool = False) -> None:
    """dry_run builds the EPUB into output/ and does nothing else: it does not
    read Telegram, send the email, or record anything in the backlog."""
    load_dotenv()
    state_dir = backlog.BACKLOG_PATH.parent
    state_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=state_dir / "run.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    failures: list[str] = []
    edition_date = datetime.now(tz=timezone.utc).astimezone().date().isoformat()

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if dry_run:
        pass
    elif bot_token:
        try:
            telegram_bot.drain_inbox(bot_token)
        except Exception as e:
            failures.append(f"Telegram inbox: {e}")
            _log(f"Telegram drain failed: {e}")
    else:
        failures.append("Telegram: TELEGRAM_BOT_TOKEN not set, inbox not drained")

    exclusions = preferences.load_exclusions()

    world_raw, world_failed_sources = ingest.fetch_category(ingest.WORLD_FEEDS)
    ai_raw, ai_failed_sources = ingest.fetch_ai_candidates()
    chile_raw, chile_failed_sources = ingest.fetch_category(ingest.CHILE_FEEDS)
    for label, failed_sources in [("World", world_failed_sources), ("AI", ai_failed_sources), ("Chile", chile_failed_sources)]:
        if failed_sources:
            failures.append(f"{label}: {len(failed_sources)} source(s) failed ({', '.join(failed_sources)})")

    world_candidates = _exclude("World", world_raw, exclusions, failures)
    ai_candidates = _exclude("AI", ai_raw, exclusions, failures)
    chile_candidates = _exclude("Chile", chile_raw, exclusions, failures)

    world_selected = _rank_clustered_category("World", world_candidates, "en", failures, exclusions)
    ai_selected = _rank_clustered_category("AI", ai_candidates, "en", failures, exclusions)
    chile_selected = _rank_flat_category("Chile", chile_candidates, "es", failures, exclusions)

    read_later_queued = read_later.take_for_edition(edition_date)

    sections = {
        "World": _embed(world_selected, failures, "World"),
        "AI": _embed(ai_selected, failures, "AI"),
        "Chile": _embed(chile_selected, failures, "Chile"),
        "Read Later": _embed_read_later(read_later_queued, failures),
    }

    try:
        pieces, analysis_failed = ingest.fetch_analysis()
        if analysis_failed:
            failures.append(f"Analysis: {len(analysis_failed)} source(s) failed ({', '.join(analysis_failed)})")
        background.match_analysis(sections["World"], pieces)
    except Exception as e:
        failures.append(f"Analysis: matching failed ({e})")
    story_state: list[dict] | None = None
    try:
        story_state = storylines.load(edition_date)
        storylines.annotate(sections["World"], story_state, edition_date)
    except Exception as e:
        story_state = None
        failures.append(f"Storylines: failed ({e})")
    background.add_background(sections["World"], failures, "World")
    background.add_background(sections["AI"], failures, "AI")
    background.add_background(sections["Chile"], failures, "Chile", "es")

    status_line = "; ".join(failures) if failures else None
    if failures:
        _log(f"Degraded run for {edition_date}: {status_line}")
    try:
        epub_bytes = epub_builder.build_epub(edition_date, sections, status_line)
    except Exception as e:
        _log(f"FATAL: EPUB build failed: {e}")
        raise

    output_dir = state_dir.parent / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / (f"edition-{edition_date}-dryrun.epub" if dry_run else f"edition-{edition_date}.epub")
    output_path.write_bytes(epub_bytes)
    _log(f"Saved local copy: {output_path}")

    if dry_run:
        _log(f"Dry run: not sent, not recorded. Status: {status_line}")
        print(output_path)
        return

    try:
        deliver.send_edition(epub_bytes, edition_date)
        _log(f"Sent edition for {edition_date} ({len(epub_bytes)} bytes). Status: {status_line}")
    except Exception as e:
        _log(f"FATAL: delivery failed: {e}")
        raise

    # Only now that the edition is actually out: a queued item stays queued
    # until it has been delivered, so a failed send or a same-day re-run
    # rebuilds the same Read Later section instead of an empty one.
    read_later.mark_delivered(read_later_queued, edition_date)
    if story_state is not None:
        storylines.save(story_state)

    # Updates get recorded too, so the next repeat check sees the latest summary.
    for entry in world_selected + ai_selected + chile_selected:
        backlog.record(entry)


if __name__ == "__main__":
    import sys

    run(dry_run="--dry-run" in sys.argv)
