"""ml/scripts/ml00_inspect_merrec.py の回帰テスト（外部通信は完全にモック化）.

実行: python3.12 -m unittest discover -s ml/tests -p 'test_*.py' -v
"""

from __future__ import annotations

import contextlib
import email.message
import http.client
import importlib.util
import io
import json
import socket
import unittest
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ml00_inspect_merrec.py"
_spec = importlib.util.spec_from_file_location("ml00_inspect_merrec", SCRIPT)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

MiB = 1024 * 1024

# ---------------------------------------------------------------- 実ネットワーク遮断

_patches: list = []


def _no_network(*args, **kwargs):
    raise AssertionError("real network access attempted in tests")


def setUpModule():  # noqa: N802
    for target in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection"):
        p = mock.patch(target, _no_network)
        p.start()
        _patches.append(p)


def tearDownModule():  # noqa: N802
    for p in _patches:
        p.stop()


# ---------------------------------------------------------------- フェイク HTTP


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, content_length="auto", fail_after=None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.chunked = False  # http.client.HTTPResponse と同じ属性（非 chunked の本文）
        self.headers = email.message.Message()
        if content_length == "auto":
            self.headers["Content-Length"] = str(len(body))
        elif content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self.read_calls: list[int] = []
        self.bytes_returned = 0
        self._fail_after = fail_after

    def read(self, n=-1):
        self.read_calls.append(n)
        if n is None or n < 0:
            raise AssertionError("unbounded read")
        if self._fail_after is not None and self.bytes_returned >= self._fail_after:
            raise TimeoutError("SECRET-TOKEN-in-exception")
        data = self._buf.read(n)
        self.bytes_returned += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """URL の部分一致でレスポンス（または例外）を返す."""

    def __init__(self, routes):
        self.routes = routes  # list[(substring, factory)]
        self.urls: list[str] = []

    def open(self, req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        self.urls.append(url)
        for key, factory in self.routes:
            if key in url:
                result = factory()
                if isinstance(result, BaseException):
                    raise result
                return result
        raise AssertionError("unexpected URL")


def json_resp(obj, **kw):
    return lambda: FakeResponse(json.dumps(obj).encode(), **kw)


def make_row(i: int, **over):
    row = {
        "user_id": 900000 + i % 3,
        "stime": f"2023-05-{1 + i % 28:02d}T10:00:00",
        "session_id": f"SESSION-SECRET-{i % 5}",
        "sequence_id": f"SEQ-{i % 4}",
        "sequence_length": 22,
        "event_id": "item_view",
        "item_id": 777000 + i,
        "product_id": f"PRODUCT-SECRET-{i % 7}",
        "name": f"DUMMY-ITEM-NAME-{i}",
        "price": float(10 + i),
        "c0_name": "Women",
        "c0_id": 1097,
        "c1_name": "Tops",
        "c1_id": 2,
        "c2_name": None,
        "c2_id": None,
        "brand_name": None,
        "brand_id": 0,
        "item_condition_id": 3,
        "item_condition_name": "Good",
        "size_name": None,
        "size_id": None,
        "color": None,
        "shipper_id": 1,
        "shipper_name": "Buyer",
    }
    row.update(over)
    return row


INFO = {
    "dataset_info": {
        "default": {
            "download_size": 123,
            "features": {c: {"dtype": t} for c, t in m.EXPECTED_SCHEMA.items()},
            "splits": {"train": {"num_examples": 1_000_000}},
        }
    }
}
STATS = {
    "num_examples": 5000,
    "partial": True,
    "statistics": [
        {"column_name": "user_id", "column_statistics": {"nan_count": 0, "min": 424242, "max": 9}},
        {
            "column_name": "event_id",
            "column_statistics": {
                "nan_count": 0,
                "frequencies": {"item_view": 10, "ARBITRARY-LABEL-XYZ": 3},
            },
        },
        {"column_name": "price", "column_statistics": {"nan_count": 0, "median": 25.0}},
        {"column_name": "INJECTED-COLUMN-ABC", "column_statistics": {"nan_count": 1}},
    ],
}
HUB = {"sha": "dd2b3c6f6f19d4814bb839ee6e8ab41926a14343", "gated": False, "note": "HUB-JUNK"}


def rows_payload(start: int, n: int, **over):
    return {"rows": [{"row_idx": start + i, "row": make_row(start + i, **over)} for i in range(n)]}


def metadata_routes(info=INFO):
    return [
        ("/api/datasets/", json_resp(HUB)),
        ("/info?", json_resp(info)),
        ("/statistics?", json_resp(STATS)),
    ]


def run_main(argv, opener):
    out, err = io.StringIO(), io.StringIO()
    code = m.main(argv, opener=opener, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def parsed(out: str) -> dict:
    result = {}
    for line in out.splitlines():
        key, _, value = line.partition(": ")
        result[key] = json.loads(value)
    return result


# ---------------------------------------------------------------- 通信量制限


class ByteBudgetTests(unittest.TestCase):
    def fetch(self, resp, total=m.TOTAL_CAP, per=m.PER_REQUEST_CAP, used=0):
        budget = m.ByteBudget(total, per)
        budget.used = used
        opener = FakeOpener([("x", lambda: resp)])
        return budget, opener

    def test_normal_response_within_limit(self):
        resp = FakeResponse(b'{"a": 1}')
        budget, opener = self.fetch(resp)
        self.assertEqual(budget.get_json(opener, "https://x/"), {"a": 1})
        self.assertEqual(budget.used, 8)

    def test_content_length_over_budget_rejected_before_body(self):
        resp = FakeResponse(b"0" * 100, content_length=6 * MiB)
        budget, opener = self.fetch(resp)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_BUDGET")
        self.assertEqual(resp.read_calls, [])
        self.assertEqual(budget.used, 0)

    def test_content_length_over_remaining_total_rejected(self):
        resp = FakeResponse(b"0" * 10)
        budget, opener = self.fetch(resp, total=100, used=95)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_BUDGET")
        self.assertEqual(resp.read_calls, [])

    def test_missing_content_length_complete_body(self):
        resp = FakeResponse(b'{"ok": true}', content_length=None)
        budget, opener = self.fetch(resp)
        self.assertEqual(budget.get_json(opener, "https://x/"), {"ok": True})
        self.assertEqual(budget.used, 12)

    def test_missing_content_length_reaching_limit_aborts_without_extra_read(self):
        resp = FakeResponse(b"a" * 1000, content_length=None)
        budget, opener = self.fetch(resp, per=100)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_BUDGET")
        self.assertEqual(resp.bytes_returned, 100)
        self.assertEqual(sum(resp.read_calls), 100)  # 上限を 1 バイトも超えて要求しない
        self.assertEqual(budget.used, 100)

    def test_invalid_content_length(self):
        for bad in ("abc", "-5", "1e3", "１２"):
            with self.subTest(bad=bad):
                resp = FakeResponse(b"{}", content_length=bad)
                budget, opener = self.fetch(resp)
                with self.assertRaises(m.InspectError) as cm:
                    budget.fetch(opener, "https://x/")
                self.assertEqual(cm.exception.code, "E_LENGTH")
                self.assertEqual(resp.read_calls, [])

    def test_content_length_mismatch_short_body(self):
        resp = FakeResponse(b"{}", content_length=10)
        budget, opener = self.fetch(resp)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_LENGTH")
        self.assertEqual(budget.used, 2)

    def test_content_length_shorter_than_body_reads_only_declared(self):
        resp = FakeResponse(b"{}EXTRA", content_length=2)
        budget, opener = self.fetch(resp)
        self.assertEqual(budget.fetch(opener, "https://x/"), b"{}")
        self.assertEqual(resp.bytes_returned, 2)

    def test_remaining_total_budget_one_byte(self):
        resp = FakeResponse(b"ab", content_length=None)
        budget, opener = self.fetch(resp, total=10, used=9)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_BUDGET")
        self.assertEqual(sum(resp.read_calls), 1)
        self.assertEqual(budget.used, 10)

        resp1 = FakeResponse(b"7", content_length=1)
        budget, opener = self.fetch(resp1, total=10, used=9)
        self.assertEqual(budget.fetch(opener, "https://x/"), b"7")
        self.assertEqual(budget.used, 10)

    def test_per_request_cap_reached(self):
        resp = FakeResponse(b"a" * (m.PER_REQUEST_CAP + 10), content_length=None)
        budget, opener = self.fetch(resp)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_BUDGET")
        self.assertEqual(budget.used, m.PER_REQUEST_CAP)
        self.assertLessEqual(max(resp.read_calls), m.CHUNK_SIZE)

    def test_total_cap_reached_blocks_further_requests(self):
        budget = m.ByteBudget(total_cap=10, per_request_cap=10)
        opener = FakeOpener([("x", lambda: FakeResponse(b"0123456789"))])
        self.assertEqual(budget.fetch(opener, "https://x/"), b"0123456789")
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_BUDGET")
        self.assertEqual(len(opener.urls), 1)  # 予算切れ後は接続もしない

    def test_json_failure_still_counts_bytes(self):
        resp = FakeResponse(b"not-json")
        budget, opener = self.fetch(resp)
        with self.assertRaises(m.InspectError) as cm:
            budget.get_json(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_JSON")
        self.assertEqual(budget.used, 8)

    def test_non_200_status_not_read(self):
        resp = FakeResponse(b"body", status=204)
        budget, opener = self.fetch(resp)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_HTTP")
        self.assertEqual(resp.read_calls, [])

    def test_http_error_body_not_read(self):
        body = mock.MagicMock()
        err = urllib.error.HTTPError("https://x/", 500, "SECRET-MSG", email.message.Message(), body)
        budget = m.ByteBudget()
        opener = FakeOpener([("x", lambda: err)])
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual((cm.exception.code, cm.exception.status), ("E_HTTP", 500))
        body.read.assert_not_called()
        self.assertEqual(budget.used, 0)

    def test_timeouts(self):
        cases = [
            TimeoutError("SECRET"),
            urllib.error.URLError(TimeoutError("SECRET")),
        ]
        for exc in cases:
            with self.subTest(exc=type(exc).__name__):
                opener = FakeOpener([("x", lambda e=exc: e)])
                with self.assertRaises(m.InspectError) as cm:
                    m.ByteBudget().fetch(opener, "https://x/")
                self.assertEqual(cm.exception.code, "E_TIMEOUT")

    def test_timeout_during_body_counts_partial_bytes(self):
        resp = FakeResponse(b"a" * (3 * m.CHUNK_SIZE), content_length=None, fail_after=1)
        budget, opener = self.fetch(resp)
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_TIMEOUT")
        self.assertEqual(budget.used, m.CHUNK_SIZE)

    def test_network_error(self):
        opener = FakeOpener([("x", lambda: urllib.error.URLError("SECRET-HOST"))])
        with self.assertRaises(m.InspectError) as cm:
            m.ByteBudget().fetch(opener, "https://x/")
        self.assertEqual(cm.exception.code, "E_NETWORK")


class RedirectTests(unittest.TestCase):
    """実際の urllib オープナー（リダイレクトハンドラ込み）を、偽の HTTPS ハンドラで検証."""

    def test_redirect_is_refused_and_not_followed(self):
        opened: list[str] = []

        class FakeHTTPS(urllib.request.HTTPSHandler):
            def https_open(self, req):
                opened.append(req.full_url)
                headers = email.message.Message()
                headers["Location"] = "https://user:SECRET-PASS@evil.example/next"
                headers["Content-Length"] = "0"
                resp = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)
                resp.msg = "Found"
                return resp

        opener = urllib.request.build_opener(m.NoRedirectHandler, FakeHTTPS)
        budget = m.ByteBudget()
        with self.assertRaises(m.InspectError) as cm:
            budget.fetch(opener, "https://datasets-server.huggingface.co/info")
        self.assertEqual((cm.exception.code, cm.exception.status), ("E_REDIRECT", 302))
        self.assertEqual(opened, ["https://datasets-server.huggingface.co/info"])

    def test_default_opener_uses_no_redirect_handler(self):
        opener = m.build_opener()
        self.assertTrue(any(isinstance(h, m.NoRedirectHandler) for h in opener.handlers))


# ---------------------------------------------------------------- 行数・引数


class ArgumentTests(unittest.TestCase):
    def assert_arg_error(self, argv):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            m.parse_args(argv)
        self.assertEqual(cm.exception.code, 2)

    def test_blocks_out_of_range_and_non_integer(self):
        for bad in ("-1", "0", "11", "2.5", "abc"):
            with self.subTest(bad=bad):
                self.assert_arg_error(["--blocks", bad])

    def test_blocks_valid_range_and_default(self):
        self.assertEqual(m.parse_args(["--blocks", "1"]).blocks, 1)
        self.assertEqual(m.parse_args(["--blocks", "10"]).blocks, 10)
        self.assertEqual(m.parse_args([]).blocks, 5)

    def test_metadata_only_is_exclusive(self):
        self.assertTrue(m.parse_args(["--metadata-only"]).metadata_only)
        self.assertIsNone(m.parse_args(["--metadata-only"]).blocks)
        self.assert_arg_error(["--metadata-only", "--blocks", "2"])

    def test_offsets_argument(self):
        self.assertEqual(m.parse_args(["--offsets", "300,100"]).offsets, [100, 300])
        for bad in ("a,b", "-1", ",".join(["0"] * 11)):
            with self.subTest(bad=bad):
                self.assert_arg_error(["--offsets", bad])


class OffsetTests(unittest.TestCase):
    def test_non_overlapping_and_in_range(self):
        for seed in range(50):
            offs = m.choose_offsets(2_000, 10, seed)
            self.assertEqual(len(offs), 10)
            self.assertTrue(all(0 <= o <= 2_000 - 100 for o in offs))
            self.assertTrue(all(b - a >= 100 for a, b in zip(offs, offs[1:], strict=False)))

    def test_seed_reproducibility(self):
        self.assertEqual(m.choose_offsets(10**9, 5, 42), m.choose_offsets(10**9, 5, 42))
        self.assertNotEqual(m.choose_offsets(10**9, 5, 42), m.choose_offsets(10**9, 5, 43))

    def test_last_valid_offset_reachable(self):
        # 行数ちょうど 10 ブロック分なら、最終オフセット n-100 が必ず含まれる
        self.assertEqual(m.choose_offsets(1_000, 10, 1), list(range(0, 1_000, 100)))
        seen = {m.choose_offsets(150, 1, s)[0] for s in range(500)}
        self.assertIn(50, seen)
        self.assertEqual(seen, set(range(51)))

    def test_small_dataset(self):
        self.assertEqual(m.choose_offsets(30, 1, 0), [0])
        self.assertEqual(m.block_length(30), 30)
        for n, blocks in ((0, 1), (30, 2), (950, 10)):
            with self.subTest(n=n, blocks=blocks), self.assertRaises(m.InspectError) as cm:
                m.choose_offsets(n, blocks, 0)
            self.assertEqual(cm.exception.code, "E_SMALL")

    def test_validate_offsets(self):
        m.validate_offsets(1_000, [0, 900])
        for offs in ([0, 50], [901]):
            with self.subTest(offs=offs), self.assertRaises(m.InspectError):
                m.validate_offsets(1_000, offs)


class RowFetchTests(unittest.TestCase):
    def test_normal_100_rows(self):
        rows = m.extract_rows(rows_payload(0, 100), 100)
        self.assertEqual(len(rows), 100)

    def test_101_rows_rejected(self):
        with self.assertRaises(m.InspectError) as cm:
            m.extract_rows(rows_payload(0, 101), 100)
        self.assertEqual(cm.exception.code, "E_ROWS")

    def test_invalid_structure(self):
        bad_payloads = [
            [],
            {"rows": "x"},
            {"rows": [1]},
            {"rows": [{"row": {"user_id": 1}}]},
            rows_payload(0, 1, price="12"),
            rows_payload(0, 1, user_id=True),
            rows_payload(0, 1, item_id=None),
        ]
        for p in bad_payloads:
            with self.subTest(p=str(p)[:40]), self.assertRaises(m.InspectError) as cm:
                m.extract_rows(p, 100)
            self.assertEqual(cm.exception.code, "E_SCHEMA")

    def test_max_10_blocks_and_1000_rows(self):
        routes = metadata_routes() + [
            ("/rows?", lambda: FakeResponse(json.dumps(rows_payload(0, 100)).encode()))
        ]
        opener = FakeOpener(routes)
        code, out, err = run_main(["--blocks", "10", "--seed", "1"], opener)
        self.assertEqual(code, 0, err)
        res = parsed(out)
        self.assertEqual(res["rows_requested"], 1000)
        self.assertEqual(res["rows_received_valid"], 1000)
        self.assertEqual(res["rows_adopted"], 1000)
        row_urls = [u for u in opener.urls if "/rows?" in u]
        self.assertEqual(len(row_urls), 10)
        self.assertTrue(all("length=100" in u for u in row_urls))

    def test_anomalous_response_stops_further_requests(self):
        calls = {"n": 0}

        def rows_factory():
            calls["n"] += 1
            n = 100 if calls["n"] == 1 else 101
            return FakeResponse(json.dumps(rows_payload(0, n)).encode())

        opener = FakeOpener(metadata_routes() + [("/rows?", rows_factory)])
        code, out, err = run_main(["--blocks", "5"], opener)
        self.assertEqual(code, 1)
        self.assertIn("E_ROWS", err)
        res = parsed(out)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(res["rows_requested"], 200)
        self.assertEqual(res["rows_received_valid"], 100)
        self.assertEqual(res["rows_adopted"], 100)

    def test_metadata_only_mode_fetches_no_rows(self):
        opener = FakeOpener(metadata_routes())
        code, out, err = run_main(["--metadata-only"], opener)
        self.assertEqual(code, 0, err)
        self.assertFalse(any("/rows?" in u for u in opener.urls))
        self.assertNotIn("rows_adopted", parsed(out))

    def test_small_dataset_end_to_end(self):
        info = json.loads(json.dumps(INFO))
        info["dataset_info"]["default"]["splits"]["train"]["num_examples"] = 30
        opener = FakeOpener(
            metadata_routes(info)
            + [("/rows?", lambda: FakeResponse(json.dumps(rows_payload(0, 30)).encode()))]
        )
        code, out, err = run_main(["--blocks", "1"], opener)
        self.assertEqual(code, 0, err)
        self.assertIn("offset=0&length=30", [u for u in opener.urls if "/rows?" in u][0])
        code, out, err = run_main(["--blocks", "2"], FakeOpener(metadata_routes(info)))
        self.assertEqual(code, 1)
        self.assertIn("E_SMALL", err)


# ---------------------------------------------------------------- プライバシー・集計


class PrivacyAndSummaryTests(unittest.TestCase):
    def full_run(self):
        routes = metadata_routes() + [
            ("/rows?", lambda: FakeResponse(json.dumps(rows_payload(0, 100)).encode()))
        ]
        return run_main(["--blocks", "2", "--seed", "3"], FakeOpener(routes))

    def test_no_identifiers_or_names_in_output(self):
        code, out, err = self.full_run()
        self.assertEqual(code, 0, err)
        text = out + err
        for secret in (
            "9000",  # user_id の実値（900000〜900002）
            "7770",  # item_id の実値
            "SESSION-SECRET",
            "PRODUCT-SECRET",
            "DUMMY-ITEM-NAME",
            "SEQ-",
            "Tops",  # 許可リスト外の c1_name
            "424242",  # user_id の統計 min
            "ARBITRARY-LABEL-XYZ",
            "INJECTED-COLUMN-ABC",
            "HUB-JUNK",
        ):
            self.assertNotIn(secret, text)
        res = parsed(out)
        self.assertEqual(res["statistics"]["columns"]["event_id"]["frequencies"]["<other>"], 3)
        self.assertEqual(res["statistics"]["columns"]["user_id"], {"nan_count": 0})
        self.assertEqual(res["statistics"]["unexpected_columns"], 1)

    def test_arbitrary_strings_in_rows_not_output(self):
        p = rows_payload(0, 3, event_id="EVIL-EVENT-STRING", c0_name="EVIL-CATEGORY")
        summary = m.summarize_rows(m.extract_rows(p, 100))
        text = json.dumps(summary)
        self.assertNotIn("EVIL", text)
        self.assertEqual(summary["event_id"], {"<other>": 3})

    def test_exception_text_not_output(self):
        def boom():
            return urllib.error.URLError("https://user:SECRET-PASSWORD@host/?token=SECRET")

        code, out, err = run_main(["--metadata-only"], FakeOpener([("/", boom)]))
        self.assertEqual(code, 1)
        self.assertNotIn("SECRET", out + err)
        self.assertIn("E_NETWORK", err)

    def test_unexpected_exception_text_not_output(self):
        def boom():
            return RuntimeError("SECRET-INTERNAL-DETAIL")

        code, out, err = run_main(["--metadata-only"], FakeOpener([("/", boom)]))
        self.assertEqual(code, 1)
        self.assertNotIn("SECRET", out + err)
        self.assertIn("E_INTERNAL", err)

    def test_even_count_median(self):
        rows = m.extract_rows(rows_payload(0, 4), 100)  # price 10, 11, 12, 13
        self.assertEqual(m.summarize_rows(rows)["price_median"], 11.5)

    def test_quantile_nearest_rank(self):
        values = [float(v) for v in range(1, 11)]
        self.assertEqual(m.quantile_nearest_rank(values, 0.1), 1.0)
        self.assertEqual(m.quantile_nearest_rank(values, 0.9), 9.0)
        self.assertEqual(m.quantile_nearest_rank(values, 0.99), 10.0)

    def test_counts_nulls_and_attribute_changes(self):
        rows = [
            make_row(0, item_id=1, user_id=1, sequence_id="S"),
            make_row(1, item_id=1, user_id=2, sequence_id="S", price=10.0),
            make_row(2, item_id=2, user_id=1, sequence_id="T", brand_name="B", brand_id=5),
            make_row(3, item_id=3, event_id="buy_start", price=40.0),
            make_row(4, item_id=3, event_id="buy_comp", price=40.0),
        ]
        rows[0]["price"] = 10.0
        rows[1]["item_condition_id"] = 1
        s = m.summarize_rows(rows)
        self.assertEqual(s["unique_items"], 3)
        self.assertEqual(s["items_with_multiple_rows"], 2)
        self.assertEqual(s["items_attr_changed"]["price"], 0)
        self.assertEqual(s["items_attr_changed"]["item_condition_id"], 1)
        self.assertEqual(s["items_attr_changed"]["name"], 2)
        self.assertEqual(s["null_counts"]["brand_name"], 4)
        self.assertEqual(s["brand_name_null_and_brand_id_0"], 4)
        self.assertEqual(s["sequence_ids_shared_by_multiple_users"], 1)
        self.assertEqual(s["items_buy_price_same"], 1)
        self.assertEqual(s["items_buy_price_different"], 0)
        self.assertEqual(s["event_id"], {"buy_comp": 1, "buy_start": 1, "item_view": 3})


# ---------------------------------------------------------------- R2: http.client を通した異常応答


class _RawSocket:
    """http.client.HTTPResponse に生のバイト列を渡すための偽ソケット（接続しない）."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self._raw)


def http_response(head: str, body: bytes = b"") -> http.client.HTTPResponse:
    raw = ("HTTP/1.1 200 OK\r\n" + head + "\r\n").encode("latin-1") + body
    resp = http.client.HTTPResponse(_RawSocket(raw), method="GET")
    resp.begin()
    return resp


def chunked(*parts: bytes, terminate: bool = True) -> bytes:
    out = b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in parts)
    return out + (b"0\r\n\r\n" if terminate else b"")


class HttpClientFramingTests(unittest.TestCase):
    def fetch(self, resp, budget=None):
        budget = budget or m.ByteBudget()
        opener = FakeOpener([("x", lambda: resp)])
        return budget, budget.fetch(opener, "https://x/")

    def assert_rejected(self, resp, code="E_LENGTH", used=0):
        budget = m.ByteBudget()
        with self.assertRaises(m.InspectError) as cm:
            self.fetch(resp, budget)
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(budget.used, used)
        return budget

    def test_normal_content_length(self):
        budget, body = self.fetch(http_response("Content-Length: 2\r\n", b"{}"))
        self.assertEqual((body, budget.used), (b"{}", 2))

    def test_conflicting_content_lengths_rejected_before_body(self):
        resp = http_response("Content-Length: 2\r\nContent-Length: 9\r\n", b"{}")
        self.assert_rejected(resp)

    def test_identical_duplicate_content_lengths_accepted(self):
        budget, body = self.fetch(
            http_response("Content-Length: 2\r\nContent-Length: 2\r\n", b"{}")
        )
        self.assertEqual((body, budget.used), (b"{}", 2))

    def test_comma_separated_content_length(self):
        budget, body = self.fetch(http_response("Content-Length: 2, 2\r\n", b"{}"))
        self.assertEqual(body, b"{}")
        for bad in ("2, 9", "2,", ",2", "2,,2", "+2", "-2", "0x2", "9" * 19):
            with self.subTest(bad=bad):
                self.assert_rejected(http_response(f"Content-Length: {bad}\r\n", b"{}"))

    def test_transfer_encoding_with_content_length_rejected(self):
        # 終端チャンクが欠落していても Content-Length 分だけ読んで成功扱いしないこと
        resp = http_response("Transfer-Encoding: chunked\r\nContent-Length: 2\r\n", b"2\r\n{}\r\n")
        self.assert_rejected(resp)

    def test_unsupported_transfer_encoding_rejected(self):
        for head in (
            "Transfer-Encoding: gzip\r\n",
            "Transfer-Encoding: gzip, chunked\r\n",
            "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n",
        ):
            with self.subTest(head=head):
                self.assert_rejected(http_response(head, chunked(b"{}")))

    def test_normal_chunked(self):
        budget, body = self.fetch(
            http_response("Transfer-Encoding: chunked\r\n", chunked(b'{"a"', b": 1}"))
        )
        self.assertEqual((json.loads(body), budget.used), ({"a": 1}, 8))

    def test_missing_terminal_chunk_counts_partial(self):
        resp = http_response("Transfer-Encoding: chunked\r\n", chunked(b"{}", terminate=False))
        self.assert_rejected(resp, used=2)  # IncompleteRead.partial の 2 バイトを計上

    def test_partial_not_double_counted_with_previous_chunk(self):
        size = m.CHUNK_SIZE + 100
        resp = http_response(
            "Transfer-Encoding: chunked\r\n", chunked(b"a" * size, terminate=False)
        )
        # 1 回目の read で CHUNK_SIZE、2 回目で残り 100 バイト＋IncompleteRead
        self.assert_rejected(resp, used=size)

    def test_cut_inside_chunk(self):
        resp = http_response("Transfer-Encoding: chunked\r\n", b'a\r\n{"x"')
        budget = m.ByteBudget()
        with self.assertRaises(m.InspectError) as cm:
            self.fetch(resp, budget)
        self.assertEqual(cm.exception.code, "E_LENGTH")
        # ライブラリがアプリに渡したバイトのみ計上（渡されない分は把握できない）
        self.assertLessEqual(budget.used, 4)

    def test_body_shorter_than_content_length(self):
        self.assert_rejected(http_response("Content-Length: 10\r\n", b"{}"), used=2)

    def test_chunked_over_budget_aborts_without_extra_read(self):
        resp = http_response("Transfer-Encoding: chunked\r\n", chunked(b"a" * 200))
        budget = m.ByteBudget(total_cap=100, per_request_cap=100)
        with self.assertRaises(m.InspectError) as cm:
            self.fetch(resp, budget)
        self.assertEqual((cm.exception.code, budget.used), ("E_BUDGET", 100))

    def test_incomplete_response_stops_fetching_and_hides_partial(self):
        partial = b'{"rows": "SECRET-PARTIAL-DATA'
        bad = chunked(partial, terminate=False)
        opener = FakeOpener(
            metadata_routes()
            + [("/rows?", lambda: http_response("Transfer-Encoding: chunked\r\n", bad))]
        )
        code, out, err = run_main(["--blocks", "3"], opener)
        self.assertEqual(code, 1)
        self.assertIn("E_LENGTH", err)
        self.assertNotIn("SECRET", out + err)
        self.assertNotIn("IncompleteRead", out + err)
        self.assertEqual(len([u for u in opener.urls if "/rows?" in u]), 1)
        res = parsed(out)
        self.assertEqual((res["rows_requested"], res["rows_adopted"]), (100, 0))
        metadata_bytes = sum(len(json.dumps(x).encode()) for x in (HUB, INFO, STATS))
        self.assertEqual(res["http_body_bytes_read"], metadata_bytes + len(partial))


class TransferEncodingParserConsistencyTests(unittest.TestCase):
    """R3: Transfer-Encoding の判定が http.client の解釈と一致すること."""

    JSON_ROWS = json.dumps(rows_payload(0, 100, name="SECRET-NAME")).encode()

    def assert_rejected_before_body(self, resp):
        budget = m.ByteBudget()
        with mock.patch.object(resp, "read", wraps=resp.read) as read:
            with self.assertRaises(m.InspectError) as cm:
                budget.fetch(FakeOpener([("x", lambda: resp)]), "https://x/")
            read.assert_not_called()
        self.assertEqual((cm.exception.code, budget.used), ("E_LENGTH", 0))

    def test_normal_and_case_insensitive_chunked(self):
        for value in ("chunked", "Chunked", "CHUNKED"):
            with self.subTest(value=value):
                resp = http_response(f"Transfer-Encoding: {value}\r\n", chunked(b"{}"))
                self.assertTrue(resp.chunked)
                budget = m.ByteBudget()
                body = budget.fetch(FakeOpener([("x", lambda r=resp: r)]), "https://x/")
                self.assertEqual((body, budget.used), (b"{}", 2))

    def test_trailing_space_or_tab_rejected_before_body(self):
        for value in ("chunked ", "chunked\t", "chunked \t"):
            with self.subTest(value=repr(value)):
                resp = http_response(f"Transfer-Encoding: {value}\r\n", chunked(b"{}"))
                self.assert_rejected_before_body(resp)

    def test_trailing_whitespace_with_unchunked_json_rejected(self):
        # Codex の再現ケース: 標準パーサーは非 chunked と判断し、生の JSON 本文を返してしまう
        for value in ("chunked ", "chunked\t"):
            with self.subTest(value=repr(value)):
                resp = http_response(f"Transfer-Encoding: {value}\r\n", self.JSON_ROWS)
                self.assertFalse(resp.chunked)
                self.assert_rejected_before_body(resp)

    def test_parser_state_mismatch_rejected(self):
        resp = http_response("Transfer-Encoding: chunked\r\n", chunked(b"{}"))
        resp.chunked = False  # 独自判定は chunked、パーサーは非 chunked
        self.assert_rejected_before_body(resp)
        resp = http_response("Content-Length: 2\r\n", b"{}")
        resp.chunked = True  # Transfer-Encoding なし、パーサーは chunked
        self.assert_rejected_before_body(resp)
        fake = FakeResponse(b"{}")
        del fake.chunked  # パーサーの状態を確認できない応答
        self.assert_rejected_before_body(fake)

    def test_rows_not_adopted_and_fetching_stops(self):
        for value in ("chunked ", "chunked\t"):
            with self.subTest(value=repr(value)):
                opener = FakeOpener(
                    metadata_routes()
                    + [
                        (
                            "/rows?",
                            lambda v=value: http_response(
                                f"Transfer-Encoding: {v}\r\n", self.JSON_ROWS
                            ),
                        )
                    ]
                )
                code, out, err = run_main(["--blocks", "3"], opener)
                self.assertEqual(code, 1)
                self.assertIn("E_LENGTH", err)
                self.assertNotIn("SECRET", out + err)
                res = parsed(out)
                self.assertEqual((res["rows_received_valid"], res["rows_adopted"]), (0, 0))
                self.assertNotIn("summary", res)
                self.assertEqual(len([u for u in opener.urls if "/rows?" in u]), 1)


# ---------------------------------------------------------------- R2: 集計・数値


class R2SummaryTests(unittest.TestCase):
    def test_sessions_use_composite_key(self):
        rows = [
            make_row(0, user_id=1, session_id="S"),
            make_row(1, user_id=2, session_id="S"),  # 別ユーザーが同じ session_id
            make_row(2, user_id=1, session_id="S"),  # 同一ユーザー・同一セッションの複数行
        ]
        s = m.summarize_rows(rows)
        self.assertEqual(s["unique_sessions_user_session"], 2)
        self.assertEqual(s["unique_session_id_values"], 1)
        self.assertNotIn("unique_sessions", s)

    def test_sequences_use_composite_key(self):
        rows = [
            make_row(0, user_id=1, sequence_id="Q"),
            make_row(1, user_id=2, sequence_id="Q"),
            make_row(2, user_id=2, sequence_id="Q"),
        ]
        s = m.summarize_rows(rows)
        self.assertEqual(s["unique_sequences_user_seq"], 2)
        self.assertEqual(s["unique_sequence_ids"], 1)
        self.assertEqual(s["sequence_ids_shared_by_multiple_users"], 1)

    def test_product_id_max_unique_items_dedups_events(self):
        rows = [
            make_row(0, product_id="P", item_id=1),
            make_row(1, product_id="P", item_id=1),
            make_row(2, product_id="P", item_id=1),
            make_row(3, product_id="P", item_id=2),
            make_row(4, product_id="Q", item_id=3),
            make_row(5, product_id="  ", item_id=4),
        ]
        s = m.summarize_rows(rows)
        self.assertEqual(s["product_id_max_unique_items"], 2)
        self.assertEqual(s["product_ids"], 2)
        self.assertEqual(s["product_ids_with_multiple_items"], 1)
        self.assertEqual(s["product_id_empty_rows"], 1)

    def test_empty_and_missing(self):
        s = m.summarize_rows([])
        self.assertEqual(s["rows_adopted"], 0)
        self.assertIsNone(s["product_id_max_unique_items"])
        self.assertIsNone(s["price_median"])
        for col in ("product_id", "session_id"):
            with self.subTest(col=col), self.assertRaises(m.InspectError) as cm:
                m.extract_rows(rows_payload(0, 1, **{col: None}), 100)
            self.assertEqual(cm.exception.code, "E_SCHEMA")

    def test_new_aggregates_do_not_output_ids(self):
        routes = metadata_routes() + [
            ("/rows?", lambda: FakeResponse(json.dumps(rows_payload(0, 100)).encode()))
        ]
        code, out, err = run_main(["--blocks", "1"], FakeOpener(routes))
        self.assertEqual(code, 0, err)
        res = parsed(out)
        self.assertEqual(res["summary"]["product_id_max_unique_items"], 15)
        self.assertEqual(res["summary"]["unique_sessions_user_session"], 15)
        for secret in ("SESSION-SECRET", "PRODUCT-SECRET", "7770", "9000"):
            self.assertNotIn(secret, out + err)


class R2NumericTests(unittest.TestCase):
    def test_non_finite_and_bool_prices_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf"), True, 10**400):
            with self.subTest(bad=repr(bad)[:20]), self.assertRaises(m.InspectError) as cm:
                m.extract_rows(rows_payload(0, 1, price=bad), 100)
            self.assertEqual(cm.exception.code, "E_SCHEMA")

    def test_finite_prices_accepted(self):
        rows = m.extract_rows(rows_payload(0, 2, price=12), 100)
        rows += m.extract_rows(rows_payload(5, 1, price=12.5), 100)
        self.assertEqual(m.summarize_rows(rows)["price_median"], 12.0)

    def test_non_standard_json_constants_rejected(self):
        budget = m.ByteBudget()
        for body in (b'{"price": NaN}', b'{"v": Infinity}', b'{"v": -Infinity}'):
            with self.subTest(body=body), self.assertRaises(m.InspectError) as cm:
                budget.get_json(FakeOpener([("x", lambda b=body: FakeResponse(b))]), "https://x/")
            self.assertEqual(cm.exception.code, "E_SCHEMA")

    def test_overflowing_number_in_rows_rejected(self):
        payload = json.dumps(rows_payload(0, 1)).replace('"price": 10.0', '"price": 1e400')
        self.assertIn("1e400", payload)
        opener = FakeOpener(
            metadata_routes() + [("/rows?", lambda: FakeResponse(payload.encode()))]
        )
        code, out, err = run_main(["--blocks", "1"], opener)
        self.assertEqual(code, 1)
        self.assertIn("E_SCHEMA", err)
        self.assertNotIn("Infinity", out)
        self.assertNotIn("NaN", out)

    def test_huge_integer_literal_is_safe_error(self):
        body = ('{"price": ' + "9" * 5000 + "}").encode()
        budget = m.ByteBudget()
        with self.assertRaises(m.InspectError) as cm:
            budget.get_json(FakeOpener([("x", lambda: FakeResponse(body))]), "https://x/")
        self.assertEqual(cm.exception.code, "E_JSON")

    def test_non_finite_statistics_filtered(self):
        payload = {
            "num_examples": 10,
            "statistics": [
                {
                    "column_name": "price",
                    "column_statistics": {
                        "nan_count": 0,
                        "min": 1.0,
                        "median": float("nan"),
                        "max": float("inf"),
                        "mean": float("-inf"),
                    },
                }
            ],
        }
        summary = m.summarize_statistics(payload)
        self.assertEqual(summary["columns"]["price"], {"nan_count": 0, "min": 1.0})
        out = io.StringIO()
        m.emit(out, "statistics", summary)
        self.assertNotIn("NaN", out.getvalue())
        self.assertNotIn("Infinity", out.getvalue())

    def test_statistics_with_overflowing_literal_end_to_end(self):
        stats = json.dumps(STATS).replace('"median": 25.0', '"median": 1e400')
        self.assertIn("1e400", stats)
        routes = [
            ("/api/datasets/", json_resp(HUB)),
            ("/info?", json_resp(INFO)),
            ("/statistics?", lambda: FakeResponse(stats.encode())),
        ]
        code, out, err = run_main(["--metadata-only"], FakeOpener(routes))
        self.assertEqual(code, 0, err)
        self.assertEqual(parsed(out)["statistics"]["columns"]["price"], {"nan_count": 0})
        self.assertNotIn("Infinity", out)


class NetworkGuardTest(unittest.TestCase):
    def test_real_socket_connection_is_blocked(self):
        with self.assertRaises(AssertionError):
            socket.create_connection(("127.0.0.1", 9))


if __name__ == "__main__":
    unittest.main()
