import os
import re
import statistics
from typing import Dict

from anki.collection import Collection
from anki.decks import DeckId
from aqt import gui_hooks, mw
from aqt.qt import QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout
from aqt.overview import Overview

def get_deck_statistics(col: Collection, deck_id: DeckId) -> Dict[str, float]:
    deck_ids = [deck_id] + [d.id for d in col.decks.children(deck_id)]
    deck_ids_str = ",".join(str(did) for did in deck_ids)

    stats: Dict[str, float] = {}

    deck_node = col.sched.deck_due_tree(deck_id)
    if col.v3_scheduler() and deck_node is not None:
        stats["DueNew"] = deck_node.new_count
        stats["DueLearning"] = deck_node.learn_count
        stats["DueReview"] = deck_node.review_count
    else:
        stats["DueNew"] = stats["DueLearning"] = stats["DueReview"] = 0

    suspended, buried, total = col.db.first("""
        SELECT
            SUM(CASE WHEN queue = -1   THEN 1 ELSE 0 END),
            SUM(CASE WHEN queue IN (-2, -3) THEN 1 ELSE 0 END),
            COUNT(*)
        FROM cards
        WHERE did = ?
    """, deck_id)
    stats["Suspended"] = suspended or 0
    stats["Buried"]    = buried    or 0
    stats["Total"]     = total     or 0

    mature, young = col.db.first(f"""
        SELECT
            SUM(CASE WHEN ivl >= 21 THEN 1 ELSE 0 END),
            SUM(CASE WHEN ivl > 0 AND ivl < 21 THEN 1 ELSE 0 END)
        FROM cards
        WHERE did IN ({deck_ids_str}) AND type = 2
    """)
    stats["Mature"] = mature or 0
    stats["Young"]  = young  or 0

    stats["Learned"] = col.db.scalar(f"""
        SELECT COUNT(*) FROM cards
        WHERE did IN ({deck_ids_str}) AND type > 0
    """) or 0
    stats["Unseen"] = col.db.scalar(f"""
        SELECT COUNT(*) FROM cards
        WHERE did IN ({deck_ids_str}) AND type = 0
    """) or 0

    new_per_day = col.decks.config_dict_for_deck_id(deck_id).get("new", {}).get("perDay", 20)
    stats["RemainingDays"] = (
        max(0, (stats["Unseen"] + new_per_day - 1) // new_per_day)
        if new_per_day > 0
        else float("inf")
    )

    stats["DueTomorrow"] = col.db.scalar(f"""
        SELECT COUNT(*) FROM cards
        WHERE did IN ({deck_ids_str}) AND queue IN (2, 3) AND due = ?
    """, col.sched.today + 1) or 0

    intervals = col.db.list(f"""
        SELECT ivl FROM cards
        WHERE did IN ({deck_ids_str}) AND type = 2 AND ivl > 0
    """)
    stats["DailyLoad"] = round(sum(1.0 / ivl for ivl in intervals)) if intervals else 0

    cutoff_ms = (col.sched.day_cutoff - 86400) * 1000
    for label, rev_type in (("TodayLearn", 0), ("TodayReview", 1),
                             ("TodayRelearn", 2), ("TodayFiltered", 3)):
        stats[label] = col.db.scalar(f"""
            SELECT COUNT(DISTINCT cid) FROM revlog
            WHERE cid IN (SELECT id FROM cards WHERE did IN ({deck_ids_str}))
            AND id > ? AND type = ?
        """, cutoff_ms, rev_type) or 0

    review_cards = col.db.all(f"""
        SELECT ivl, factor FROM cards
        WHERE did IN ({deck_ids_str}) AND type = 2
    """)
    if review_cards:
        ivls    = [r[0] for r in review_cards if r[0] > 0]
        factors = [r[1] / 1000.0 for r in review_cards if r[1] > 0]
        stats["MedianInterval"]   = statistics.median(ivls)    if ivls    else 0
        stats["MedianEaseFactor"] = statistics.median(factors) if factors else 0
    else:
        stats["MedianInterval"] = stats["MedianEaseFactor"] = 0

    try:
        difficulties = col.db.list(f"""
            SELECT json_extract(data, '$.d') FROM cards
            WHERE did IN ({deck_ids_str}) AND type = 2
            AND json_extract(data, '$.d') IS NOT NULL
        """)
        stats["MedianDifficulty"] = (
            statistics.median(d * 10 for d in difficulties) if difficulties else 0
        )
    except Exception:
        stats["MedianDifficulty"] = 0

    try:
        stabilities = col.db.list(f"""
            SELECT json_extract(data, '$.s') FROM cards
            WHERE did IN ({deck_ids_str}) AND type = 2
            AND json_extract(data, '$.s') IS NOT NULL
        """)
        stats["MedianStability"] = statistics.median(stabilities) if stabilities else 0
    except Exception:
        stats["MedianStability"] = 0

    return stats


# num of cards that passed 21 day threshold
def get_maturity_stats(deck_id: DeckId) -> Dict[str, int]:
    deck_ids = [deck_id] + [d.id for d in mw.col.decks.children(deck_id)]
    deck_ids_str = ",".join(str(did) for did in deck_ids)
    cutoff_ms = (mw.col.sched.day_cutoff - 86400) * 1000

    graduated = mw.col.db.scalar(f"""
        SELECT COUNT(*)
        FROM revlog r
        JOIN cards c ON r.cid = c.id
        WHERE r.id > ?
          AND r.lastIvl < 21
          AND r.ivl >= 21
          AND c.did IN ({deck_ids_str})
    """, cutoff_ms)

    return {"TodayGraduated": graduated or 0}


def calculate_today_stats(card_type: str = "both", deck_id: DeckId = None) -> Dict[str, object]:
    cutoff_ms = (mw.col.sched.day_cutoff - 86400) * 1000

    type_condition = {
        "new": "AND r.type = 0",
        "review": "AND r.type = 1",
    }.get(card_type, "")

    if deck_id is not None:
        deck_ids = [deck_id] + [d.id for d in mw.col.decks.children(deck_id)]
        deck_ids_str = ",".join(str(did) for did in deck_ids)
        row = mw.col.db.first(f"""
            SELECT
                COUNT(*) AS card_count,
                SUM(r.time) AS total_time_ms,
                SUM(CASE WHEN r.ease = 1 THEN 1 ELSE 0 END) AS again_count
            FROM revlog r
            JOIN cards c ON r.cid = c.id
            WHERE r.id > ?
            {type_condition}
            AND c.did IN ({deck_ids_str})
        """, cutoff_ms)
    else:
        row = mw.col.db.first(f"""
            SELECT
                COUNT(*) AS card_count,
                SUM(time) AS total_time_ms,
                SUM(CASE WHEN ease = 1 THEN 1 ELSE 0 END) AS again_count
            FROM revlog
            WHERE id > ?
            {type_condition}
        """, cutoff_ms)

    p = card_type.capitalize()
    if row and row[0]:
        count, time_ms, again = row[0], row[1] or 0, row[2] or 0
        return {
            f"{p}TodayCardCount":  count,
            f"{p}TodayMinutes":    round(time_ms / 60_000),
            f"{p}SecondsPerCard":  round(time_ms / 1000 / count, 1),
            f"{p}AgainCount":      again,
            f"{p}AgainPercent":    round(again / count * 100),
        }
    return {
        f"{p}TodayCardCount": 0,
        f"{p}TodayMinutes":   0,
        f"{p}SecondsPerCard": "N/A",
        f"{p}AgainCount":     0,
        f"{p}AgainPercent":   "N/A",
    }

_FIELD_RE = re.compile(r"{{\s*([^}:]+)\s*}}")

def render_anki_template(template: str, data: Dict[str, object]) -> str:
    return _FIELD_RE.sub(lambda m: str(data.get(m.group(1), "")), template)

OVERVIEW_TMPL = """
<style>
#overviewtable > * { margin: auto; text-align: center; }
th, td { text-align: center; padding: 0 10px; }
th { border-right: 2px solid grey; }
.root_table table th { border: none; }
.value { color: var(--fg-subtle); }
.root_table { border-spacing: 0 25px; }
.spacer { height: 15px; }
.right { text-align: right; }
.table_title { line-height: 2; }
</style>

<h3 class="table_title">Deck Composition</h3>
<table>
    <tr>
        <td>Young</td><td>Mature</td><td>Learned</td>
        <td>Unseen</td><td>Suspended</td><td>Buried</td><td>Total</td>
    </tr>
    <tr>
        <td class="learn-count">{{Young}}</td>
        <td class="review-count">{{Mature}}</td>
        <td class="review-count">{{Learned}}</td>
        <td class="new-count">{{Unseen}}</td>
        <td class="value">{{Suspended}}</td>
        <td class="value">{{Buried}}</td>
        <td class="value">{{Total}}</td>
    </tr>
</table>

<h3 class="table_title">Due</h3>
<table>
    <tr>
        <td>New</td><td>Learning</td><td>Review</td>
        <td>Tomorrow</td><td>Daily load</td><td>Days left</td>
    </tr>
    <tr>
        <td class="new-count">{{DueNew}}</td>
        <td class="learn-count">{{DueLearning}}</td>
        <td class="review-count">{{DueReview}}</td>
        <td class="value">{{DueTomorrow}}</td>
        <td class="value">{{DailyLoad}}</td>
        <td class="value">{{RemainingDays}}</td>
    </tr>
</table>

<h3 class="table_title">Today's study</h3>
<table>
    <tr>
        <td></td>
        <td>Cards</td><td>Minutes</td><td>Seconds/card</td>
        <td>Again count</td><td>Again %</td>
    </tr>
    <tr>
        <td class="right">Review</td>
        <td class="value">{{ReviewTodayCardCount}}</td>
        <td class="value">{{ReviewTodayMinutes}}</td>
        <td class="value">{{ReviewSecondsPerCard}}</td>
        <td class="value">{{ReviewAgainCount}}</td>
        <td class="value">{{ReviewAgainPercent}}</td>
    </tr>
    <tr>
        <td class="right">New</td>
        <td class="value">{{NewTodayCardCount}}</td>
        <td class="value">{{NewTodayMinutes}}</td>
        <td class="value">{{NewSecondsPerCard}}</td>
        <td class="value">{{NewAgainCount}}</td>
        <td class="value">{{NewAgainPercent}}</td>
    </tr>
    <tr>
        <td class="right">All</td>
        <td class="value">{{BothTodayCardCount}}</td>
        <td class="value">{{BothTodayMinutes}}</td>
        <td class="value">{{BothSecondsPerCard}}</td>
        <td class="value">{{BothAgainCount}}</td>
        <td class="value">{{BothAgainPercent}}</td>
    </tr>
    <tr class="spacer"></tr>
    <tr>
        <td></td>
        <td>Learn</td><td>Review</td><td>Graduated</td>
        <td>Filtered</td><td>Relearn</td>
    </tr>
    <tr>
        <td></td>
        <td class="value">{{TodayLearn}}</td>
        <td class="value">{{TodayReview}}</td>
        <td class="value">{{TodayGraduated}}</td>
        <td class="value">{{TodayFiltered}}</td>
        <td class="value">{{TodayRelearn}}</td>
    </tr>
</table>
<br />
"""


def _build_overview_stats() -> Dict[str, object]:
    deck_id = mw.col.decks.get_current_id()
    return (
        get_deck_statistics(mw.col, deck_id)
        | get_maturity_stats(deck_id)
        | calculate_today_stats("new", deck_id)
        | calculate_today_stats("review", deck_id)
        | calculate_today_stats("both", deck_id)
    )


def _get_template() -> str:
    config = mw.addonManager.getConfig(__name__)
    template = config.get("template") if config else None
    return template if isinstance(template, str) else OVERVIEW_TMPL


def _overview_table_html(_self) -> str:
    return render_anki_template(_get_template(), _build_overview_stats())


def _overview_table_with_study_button(self) -> str:
    return _overview_table_html(self) + self.mw.button("study", "Study Now", id="study", extra=" autofocus")


Overview._table = _overview_table_with_study_button


def _inject_table_into_congrats(web) -> None:
    if os.path.basename(web.page().url().path()) not in ("congrats", "congrats.html"):
        return

    css_path = web.webBundlePath("css/overview.css")
    table_html = (
        _overview_table_html(None)
        .replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("${", "\\${")
    )

    web.eval("""
        const link = document.createElement('link');
        link.rel = 'stylesheet';
        link.type = 'text/css';
        link.href = """ + repr(css_path) + """;
        document.head.appendChild(link);

        const div = document.createElement('div');
        div.id = 'overviewtable';
        div.innerHTML = `""" + table_html + """`;
        document.body.prepend(div);
    """)


try:
    gui_hooks.webview_did_inject_style_into_page.append(_inject_table_into_congrats)
except Exception as exc:
    print(exc)


class _ConfigDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("qoverview config")
        self.setMinimumWidth(700)
        self.setMinimumHeight(640)
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        help_text = (
            "<b>Custom template</b>: use <code>{{FieldName}}</code> syntax. "
            "Leave empty to use the built-in default.<br><br>"
            "<b>Available fields:</b> "
            "<ul>"
            "<li> Young, Mature, Learned, Unseen, Suspended, Buried, Total"
            "<li> DueNew, DueLearning, DueReview, DueTomorrow, DailyLoad, RemainingDays"
            "<li> MedianInterval, MedianEaseFactor, MedianDifficulty, MedianStability"
            "<li> TodayLearn, TodayReview, TodayRelearn, TodayFiltered, TodayGraduated"
            "<li> NewTodayCardCount, NewTodayMinutes, NewSecondsPerCard, NewAgainCount, NewAgainPercent"
            "<li> ReviewTodayCardCount, ReviewTodayMinutes, ReviewSecondsPerCard, ReviewAgainCount, ReviewAgainPercent"
            "<li> BothTodayCardCount, BothTodayMinutes, BothSecondsPerCard, BothAgainCount, BothAgainPercent"
            "</ul>"
        )
        label = QLabel(help_text)
        label.setWordWrap(True)
        label.setOpenExternalLinks(False)
        layout.addWidget(label)

        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText("Leave empty to use the built-in default...")
        font = self.editor.font()
        font.setFamily("Courier")
        self.editor.setFont(font)
        config = mw.addonManager.getConfig(__name__)
        self.editor.setPlainText(config.get("template") or "" if config else "")
        layout.addWidget(self.editor)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self):
        val = self.editor.toPlainText().strip()
        config = mw.addonManager.getConfig(__name__) or {}
        config["template"] = val if val else None
        mw.addonManager.writeConfig(__name__, config)
        self.accept()


def _show_config():
    _ConfigDialog(mw).exec()


mw.addonManager.setConfigAction(__name__, _show_config)