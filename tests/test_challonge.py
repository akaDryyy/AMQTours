import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from modules.main.eloscrape import EloScrape
from stats.assets.Challonge import (
    BracketRequest,
    ChallongeFetchError,
    load_challonge_matches,
    parse_challonge_page,
)


URL = "https://challonge.com/example"
BRACKET_URL = "https://challonge.com/api/iris/tournament/bracket.json?url=example"
FIRST = {"id": 1, "display_name": "alpha (10) bravo (10) | Total = 20"}
SECOND = {"id": 2, "display_name": "charlie (10) delta (10) | Total = 20"}


def modern_page():
    row = "a:" + json.dumps(["$", "component", None, {"tournamentSummary": {"data": {
        "id": "42", "type": "tournament_summary",
        "attributes": {"url": "example", "started_at": "2026-12-09T13:13:17Z"},
    }}}]) + "\n"
    return "".join(f"<script>self.__next_f.push({json.dumps([1, part])})</script>" for part in (row[:61], row[61:]))


def bracket(round_count=3, state="complete"):
    return {"tournament": {"id": 42}, "participants": {"1": FIRST, "2": SECOND},
            "matches_by_round": {str(i): [{
                "id": 100 + i, "round": i, "state": state, "player1_id": 1,
                "player2_id": 2, "scores": [3, 1], "winner_id": 1, "loser_id": 2,
            }] for i in range(1, round_count + 1)}}


def response(url, text="", data=None, status=200):
    return SimpleNamespace(url=url, text=text, status_code=status, json=Mock(return_value=data))


class ChallongeParserTests(unittest.TestCase):
    def test_legacy_supports_both_score_formats_and_does_not_need_theme_store(self):
        data = {"matches_by_round": {"1": [
            {"player1": FIRST, "player2": SECOND, "scores": {"1": "3", "2": "2"}},
            {"player1": FIRST, "player2": SECOND, "scores": [0, 0], "state": "complete"},
        ]}}
        html = '<div class="start-time">December 9, 2026 1:13 PM UTC</div>'
        html += f"<script>window._initialStoreState['TournamentStore'] = {json.dumps(data)};</script>"
        parsed = parse_challonge_page(html, URL, tzinfos={"UTC": 0})
        self.assertEqual(parsed["time"].isoformat(), "2026-12-09T13:13:00+00:00")
        self.assertEqual([m["scores"] for m in parsed["matches_by_round"]["1"]], [["3", "2"], [0, 0]])

    def test_modern_stats_loader_resolves_participants_and_rounds(self):
        request = parse_challonge_page(modern_page(), URL)
        self.assertIsInstance(request, BracketRequest)
        self.assertEqual(request.url, BRACKET_URL)
        with patch("stats.assets.Challonge.Session") as session:
            get = session.return_value.__enter__.return_value.get
            get.side_effect = [response(URL, modern_page()), response(BRACKET_URL, data=bracket())]
            data = load_challonge_matches(URL)
        match = data["matches_by_round"]["3"][0]
        self.assertEqual((match["player1"], match["player2"], match["scores"]), (FIRST, SECOND, [3, 1]))

    def test_nonempty_unrecognized_page_reports_format_problem(self):
        with self.assertRaisesRegex(ChallongeFetchError, "no supported bracket data"):
            parse_challonge_page("<html><head><title>Bracket</title></head></html>", URL)


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scraper = EloScrape(temp.name, 1, "A1", "test", 12, 2.5, 7, 0.1, 0.04, cache_mode="usual")
        (self.root / "ids.csv").write_text("Player Name,Player ID\nalpha,1\nbravo,2\ncharlie,3\ndelta,4\n", encoding="utf-8")
        (self.root / "tourlist.txt").write_text(URL + "\n", encoding="utf-8")
        self.state = self.root / "eloscrape_state.json"
        self.state.write_text('{"version": 2, "tour_ids": ["example"]}', encoding="utf-8")
        self.cache = Mock(id=7)
        self.cache.get_all_values.return_value = [self.scraper.CACHE_HEADERS] + [
            ["1", "usual", "example", URL, "2026-12-09T13:13:17Z", str(i),
             "1", FIRST["display_name"], "2", SECOND["display_name"], "1", "2", "3", "1", "3"]
            for i in (1, 2, 3)
        ]
        creds = Mock()
        creds.open.return_value.worksheet.return_value = self.cache
        credential_patch = patch("modules.main.eloscrape.readCredentials", return_value=creds)
        credential_patch.start()
        self.addCleanup(credential_patch.stop)
        session_patch = patch("modules.main.eloscrape.AsyncSession", return_value=MagicMock())
        self.session = session_patch.start().return_value.__aenter__.return_value
        self.session.get = AsyncMock()
        self.addCleanup(session_patch.stop)

    async def refresh(self, url=URL):
        await self.scraper.eloscrape(saveToSheet=False, force_refresh_tour_urls=[url])

    async def test_failed_refresh_preserves_shared_cache_and_local_state(self):
        state = self.state.read_bytes()
        for data, status in [(None, 503), (bracket(2), 200), (bracket(state="open"), 200)]:
            with self.subTest(status=status, data=data):
                self.session.get.side_effect = [response(URL, modern_page()), response(BRACKET_URL, data=data, status=status)]
                with self.assertRaises(ChallongeFetchError):
                    await self.refresh()
                self.cache.spreadsheet.batch_update.assert_not_called()
                self.cache.delete_rows.assert_not_called()
                self.cache.append_rows.assert_not_called()
                self.assertEqual(self.state.read_bytes(), state)

    async def test_failed_new_tour_does_not_change_tourlist(self):
        self.session.get.return_value = response(URL, status=503)
        with self.assertRaises(ChallongeFetchError):
            await self.refresh("https://challonge.com/new-tour")
        self.assertEqual((self.root / "tourlist.txt").read_text(encoding="utf-8"), URL + "\n")

    async def test_successful_refresh_replaces_cache_in_one_batch_and_replays(self):
        self.session.get.side_effect = [response(URL, modern_page()), response(BRACKET_URL, data=bracket())]
        await self.refresh()
        self.cache.delete_rows.assert_not_called()
        self.cache.spreadsheet.batch_update.assert_called_once()
        requests = self.cache.spreadsheet.batch_update.call_args.args[0]["requests"]
        self.assertEqual(requests[0]["deleteDimension"]["range"]["startIndex"], 1)
        self.assertEqual(requests[0]["deleteDimension"]["range"]["endIndex"], 4)
        self.assertEqual(len(requests[1]["appendCells"]["rows"]), 3)
        history = json.loads((self.root / "elo_history.json").read_text(encoding="utf-8"))
        self.assertEqual(history[0]["tour_id"], "example")
        self.assertEqual(sorted(history[0]["teams"].values()), ["0W 3L 0D", "3W 0L 0D"])
