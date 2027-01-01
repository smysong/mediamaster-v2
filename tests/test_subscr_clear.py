import os
import sqlite3
import sys
import types
import unittest


def _load_parser_class():
    # Stub optional third-party imports not needed for DB clearing logic
    for mod_name in ("bs4", "requests", "feedparser"):
        if mod_name not in sys.modules:
            m = types.ModuleType(mod_name)
            if mod_name == "bs4":
                m.BeautifulSoup = object
            elif mod_name == "requests":
                m.RequestException = Exception
            sys.modules[mod_name] = m
    os.makedirs("/tmp/log", exist_ok=True)
    import subscr
    return subscr.DouBanRSSParser


class TestClearAllSubscriptionData(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE RSS_MOVIES (title TEXT, douban_id TEXT, year INTEGER, url TEXT, sub_title TEXT, status TEXT)")
        cur.execute("CREATE TABLE RSS_TVS (title TEXT, douban_id TEXT, episode INTEGER, year INTEGER, url TEXT, sub_title TEXT, season INTEGER, status TEXT)")
        cur.execute("CREATE TABLE MISS_MOVIES (id INTEGER PRIMARY KEY, title TEXT, year INTEGER, douban_id TEXT)")
        cur.execute("CREATE TABLE MISS_TVS (id INTEGER PRIMARY KEY, title TEXT, year INTEGER, season INTEGER, missing_episodes TEXT, douban_id TEXT)")

        # Douban-synced rows
        cur.execute("INSERT INTO RSS_MOVIES VALUES ('豆瓣电影', '1292052', 1994, '', '', 'wish')")
        cur.execute("INSERT INTO RSS_TVS VALUES ('豆瓣剧集', '25845392', 12, 2024, '', '', 1, 'wish')")
        cur.execute("INSERT INTO MISS_MOVIES (title, year, douban_id) VALUES ('豆瓣电影', 1994, '1292052')")
        cur.execute("INSERT INTO MISS_TVS (title, year, season, missing_episodes, douban_id) VALUES ('豆瓣剧集', 2024, 1, '1,2', '25845392')")

        # Manual / search rows (douban_id is manual*, NULL, or empty)
        cur.execute("INSERT INTO MISS_MOVIES (title, year, douban_id) VALUES ('手动电影', 2025, 'manual1')")
        cur.execute("INSERT INTO MISS_MOVIES (title, year, douban_id) VALUES ('搜索电影', 2025, NULL)")
        cur.execute("INSERT INTO MISS_MOVIES (title, year, douban_id) VALUES ('空ID电影', 2025, '')")
        cur.execute("INSERT INTO MISS_TVS (title, year, season, missing_episodes, douban_id) VALUES ('雪中悍刀行', 2026, 1, '1,2,3,4', NULL)")
        cur.execute("INSERT INTO MISS_TVS (title, year, season, missing_episodes, douban_id) VALUES ('手动剧集', 2025, 1, '1,2', 'manual-1')")
        self.conn.commit()

        ParserCls = _load_parser_class()
        self.parser = ParserCls.__new__(ParserCls)
        self.parser.db_connection = self.conn
        self.parser.valid_user_ids = []

    def tearDown(self):
        self.conn.close()

    def test_clear_preserves_manual_and_search_subscriptions(self):
        self.parser.clear_all_subscription_data()
        cur = self.conn.cursor()

        # Douban RSS tables must be emptied
        self.assertEqual(cur.execute("SELECT COUNT(*) FROM RSS_MOVIES").fetchone()[0], 0)
        self.assertEqual(cur.execute("SELECT COUNT(*) FROM RSS_TVS").fetchone()[0], 0)

        # Douban-sourced rows in MISS_* must be removed, while manual/search rows survive
        miss_movies = sorted(r[0] for r in cur.execute("SELECT title FROM MISS_MOVIES").fetchall())
        miss_tvs = sorted(r[0] for r in cur.execute("SELECT title FROM MISS_TVS").fetchall())
        self.assertEqual(miss_movies, sorted(["手动电影", "搜索电影", "空ID电影"]))
        self.assertEqual(miss_tvs, sorted(["雪中悍刀行", "手动剧集"]))

    def test_run_without_valid_douban_ids_preserves_manual_subscriptions(self):
        self.parser.fetch_rss_data = lambda: []
        self.parser.run()
        cur = self.conn.cursor()
        miss_tvs = sorted(r[0] for r in cur.execute("SELECT title FROM MISS_TVS").fetchall())
        self.assertEqual(miss_tvs, sorted(["雪中悍刀行", "手动剧集"]))


if __name__ == "__main__":
    unittest.main()
