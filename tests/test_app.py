import csv
import io
import re

import pytest

from road_ingest import service
from road_ingest.db import connect

HEADER = ["片段号", "路段", "车道", "起始米数", "终止米数"]


def csv_bytes(rows, header=HEADER) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def csrf(client) -> str:
    response = client.get("/")
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))
    assert match, "CSRF token missing from index page"
    return match.group(1)


def upload(client, rows, header=HEADER, filename="batch.csv"):
    return client.post(
        "/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(csv_bytes(rows, header)), filename),
        },
        content_type="multipart/form-data",
    )


def decide(client, pair_uid, action="confirm", expected_state="pending"):
    return client.post(
        f"/pairs/{pair_uid}/decide",
        data={
            "csrf_token": csrf(client),
            "action": action,
            "expected_state": expected_state,
        },
        follow_redirects=True,
    )


def pair_rows(app):
    conn = connect(app.config["DATABASE"])
    try:
        return conn.execute("SELECT * FROM pairs ORDER BY a_no, b_no").fetchall()
    finally:
        conn.close()


def confirmed_uids(app):
    return {
        row["pair_uid"] for row in pair_rows(app) if row["state"] == "confirmed"
    }


def download_rows(client):
    response = client.get("/download")
    assert response.status_code == 200
    text = response.data.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text)))


SAMPLE = [
    ["G101-U-001", "G101 城南段", "上行", "0", "500"],
    ["G101-U-002", "G101 城南段", "上行", "480", "960"],
    ["G101-U-003", "G101 城南段", "上行", "1000", "1500"],
    ["G101-U-004", "G101 城南段", "上行", "1400", "1800"],
    ["G101-D-001", "G101 城南段", "下行", "0", "300"],
    ["G101-D-002", "G101 城南段", "下行", "300", "600"],
    ["G102-U-001", "G102 城北段", "上行", "0", "750"],
    ["G102-U-002", "G102 城北段", "上行", "700", "1100"],
]


def test_sample_import_finds_positive_overlaps_only(client, app):
    response = upload(client, SAMPLE)
    assert response.status_code == 200
    assert "批次 #1" in response.get_data(as_text=True)

    pairs = pair_rows(app)
    assert [(p["a_no"], p["b_no"], p["overlap_m"]) for p in pairs] == [
        ("G101-U-001", "G101-U-002", "20"),
        ("G101-U-003", "G101-U-004", "100"),
        ("G102-U-001", "G102-U-002", "50"),
    ]
    assert all(p["state"] == "pending" for p in pairs)


def test_touching_endpoints_lane_and_section_are_not_pairs(client, app):
    upload(
        client,
        [
            ["A", "S1", "L1", "0", "100"],
            ["B", "S1", "L1", "100", "200"],  # touching, zero overlap
            ["C", "S1", "L2", "50", "150"],  # different lane
            ["D", "S2", "L1", "50", "150"],  # different section
            ["E", "S1", "L1", "99.5", "200"],  # 0.5 m overlap with A
        ],
    )
    pairs = pair_rows(app)
    assert [(p["a_no"], p["b_no"], p["overlap_m"]) for p in pairs] == [
        ("A", "E", "0.5"),
        ("B", "E", "100"),
    ]


def test_pending_pairs_block_both_segments_until_confirmed(client, app):
    upload(client, SAMPLE)
    rows = download_rows(client)
    assert rows[0] == HEADER
    assert [r[0] for r in rows[1:]] == ["G101-D-001", "G101-D-002"]

    for p in pair_rows(app):
        response = decide(client, p["pair_uid"], "confirm")
        assert "已认定为复拍" in response.get_data(as_text=True)

    rows = download_rows(client)
    assert [r[0] for r in rows[1:]] == [
        "G101-U-001",
        "G101-U-002",
        "G101-U-003",
        "G101-U-004",
        "G101-D-001",
        "G101-D-002",
        "G102-U-001",
        "G102-U-002",
    ]


def test_confirmed_pair_blocks_segment_that_has_another_pending_pair(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
            ["C", "S", "L", "120", "200"],
        ],
    )
    pairs = {(p["a_no"], p["b_no"]): p for p in pair_rows(app)}
    assert set(pairs) == {("A", "B"), ("B", "C")}
    decide(client, pairs[("A", "B")]["pair_uid"], "confirm")
    # A-B is settled; B still has a pending pair with C, so only C is left
    # out and B is held back by that pending pair.  A stays exportable.
    assert [r[0] for r in download_rows(client)[1:]] == ["A"]

    decide(client, pairs[("B", "C")]["pair_uid"], "confirm")
    assert sorted(r[0] for r in download_rows(client)[1:]) == ["A", "B", "C"]


def test_download_uses_stored_state_without_recomputing_overlap(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "200", "300"],
        ],
    )
    assert [r[0] for r in download_rows(client)[1:]] == ["A", "B"]

    # Write geometry that now overlaps directly into SQLite, bypassing the
    # service.  Download must not notice or create a pair on the fly.
    conn = connect(app.config["DATABASE"])
    try:
        conn.execute(
            "UPDATE segments SET start_m = '50', end_m = '150' WHERE segment_no = 'B'"
        )
    finally:
        conn.close()
    assert pair_rows(app) == []
    assert [r[0] for r in download_rows(client)[1:]] == ["A", "B"]


def test_correction_voids_decision_and_old_page_submission(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    old_uid = pair_rows(app)[0]["pair_uid"]
    decide(client, old_uid, "confirm")
    assert len(confirmed_uids(app)) == 1

    # Correct A so it still overlaps B, though the overlap length changed.
    response = upload(client, [["A", "S", "L", "0", "90"]])
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "作废旧认定" in html
    assert "1" in html

    pairs = pair_rows(app)
    assert len(pairs) == 1
    assert pairs[0]["state"] == "pending"
    assert pairs[0]["pair_uid"] != old_uid
    assert pairs[0]["overlap_m"] == "40"
    assert [r[0] for r in download_rows(client)[1:]] == []

    conn = connect(app.config["DATABASE"])
    try:
        voided = conn.execute(
            "SELECT * FROM decisions WHERE pair_uid = ? AND action = 'void'", (old_uid,)
        ).fetchall()
    finally:
        conn.close()
    assert len(voided) == 1

    # A page holding the old UID cannot resurrect the old decision.
    response = decide(client, old_uid, "confirm")
    assert "作废" in response.get_data(as_text=True) or "过期" in response.get_data(as_text=True)
    assert pair_rows(app)[0]["state"] == "pending"


def test_correcting_back_to_original_requires_new_review(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    original = pair_rows(app)[0]
    decide(client, original["pair_uid"], "confirm")
    assert len(confirmed_uids(app)) == 1

    upload(client, [["A", "S", "L", "0", "120"]])
    mid = pair_rows(app)[0]
    assert mid["state"] == "pending"

    upload(client, [["A", "S", "L", "0", "100"]])
    restored = pair_rows(app)[0]
    assert restored["state"] == "pending"
    assert restored["pair_uid"] not in {original["pair_uid"], mid["pair_uid"]}
    assert [r[0] for r in download_rows(client)[1:]] == []

    # Confirming the restored pair is a fresh decision on a fresh UID.
    decide(client, restored["pair_uid"], "confirm")
    assert sorted(r[0] for r in download_rows(client)[1:]) == ["A", "B"]


def test_identical_resubmission_is_not_a_correction(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    pair = pair_rows(app)[0]
    decide(client, pair["pair_uid"], "confirm")

    response = upload(
        client,
        [
            ["A", "S", "L", "0.000", "100.0"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    html = response.get_data(as_text=True)
    assert "原样重报" in html
    after = pair_rows(app)[0]
    assert after["pair_uid"] == pair["pair_uid"]
    assert after["state"] == "confirmed"
    conn = connect(app.config["DATABASE"])
    try:
        revisions = {
            r["segment_no"]: r["revision"]
            for r in conn.execute("SELECT segment_no, revision FROM segments")
        }
        voids = conn.execute(
            "SELECT COUNT(*) AS n FROM decisions WHERE action = 'void'"
        ).fetchone()["n"]
    finally:
        conn.close()
    assert revisions == {"A": 0, "B": 0}
    assert voids == 0
    assert sorted(r[0] for r in download_rows(client)[1:]) == ["A", "B"]


def test_recompute_only_pairs_involving_changed_segments(client, app):
    upload(
        client,
        [
            ["A1", "S1", "L1", "0", "100"],
            ["B1", "S1", "L1", "50", "150"],
            ["A2", "S2", "L2", "0", "100"],
            ["B2", "S2", "L2", "50", "150"],
        ],
    )
    by_pair = {(p["a_no"], p["b_no"]): p for p in pair_rows(app)}
    decide(client, by_pair[("A1", "B1")]["pair_uid"], "confirm")
    decide(client, by_pair[("A2", "B2")]["pair_uid"], "confirm")

    upload(client, [["A1", "S1", "L1", "0", "120"]])
    pairs = {(p["a_no"], p["b_no"]): p for p in pair_rows(app)}
    assert pairs[("A2", "B2")]["pair_uid"] == by_pair[("A2", "B2")]["pair_uid"]
    assert pairs[("A2", "B2")]["state"] == "confirmed"
    assert pairs[("A1", "B1")]["state"] == "pending"
    assert pairs[("A1", "B1")]["pair_uid"] != by_pair[("A1", "B1")]["pair_uid"]

    conn = connect(app.config["DATABASE"])
    try:
        batch = conn.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert batch["pairs_created"] == 1
    assert batch["pairs_removed"] == 1
    assert batch["decisions_voided"] == 1


def test_batch_is_recomputed_against_final_state(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    # One batch moves A away and also pulls B away; the intermediate state
    # would create a pair, the final state must not.
    response = upload(
        client,
        [
            ["A", "T", "L", "0", "100"],
            ["B", "S", "L", "300", "400"],
        ],
    )
    assert response.status_code == 200
    assert pair_rows(app) == []
    assert sorted(r[0] for r in download_rows(client)[1:]) == ["A", "B"]

    # A later batch creates a new overlap with an existing untouched segment.
    upload(client, [["C", "T", "L", "90", "200"]])
    pairs = pair_rows(app)
    assert [(p["a_no"], p["b_no"], p["state"]) for p in pairs] == [
        ("A", "C", "pending")
    ]
    assert [r[0] for r in download_rows(client)[1:]] == ["B"]


def test_import_is_atomic_when_pair_recompute_fails(client, app, monkeypatch):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    original_uid = pair_rows(app)[0]["pair_uid"]

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated failure during pair recompute")

    monkeypatch.setattr(service, "pair_token", boom)

    with pytest.raises(RuntimeError, match="simulated failure"):
        client.post(
            "/import",
            data={
                "csrf_token": csrf(client),
                "file": (
                    io.BytesIO(
                        csv_bytes(
                            [
                                ["A", "S", "L", "0", "120"],
                                ["C", "S", "L", "200", "300"],
                            ]
                        )
                    ),
                    "fail.csv",
                ),
            },
            content_type="multipart/form-data",
        )

    conn = connect(app.config["DATABASE"])
    try:
        segments = {
            r["segment_no"]: dict(r)
            for r in conn.execute("SELECT * FROM segments")
        }
        pairs = conn.execute("SELECT * FROM pairs").fetchall()
        batches = conn.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"]
        items = conn.execute("SELECT COUNT(*) AS n FROM batch_items").fetchone()["n"]
    finally:
        conn.close()
    assert set(segments) == {"A", "B"}
    assert segments["A"]["end_m"] == "100"
    assert segments["A"]["revision"] == 0
    assert len(pairs) == 1
    assert pairs[0]["pair_uid"] == original_uid
    assert pairs[0]["state"] == "pending"
    assert batches == 1
    assert items == 2


@pytest.mark.parametrize(
    "rows,header,message",
    [
        (
            [["A", "S", "L", "0", "100"]],
            ["片段号", "路段", "车道", "起始米数"],
            "表头缺少列",
        ),
        (
            [["A", "S", "L", "0", "100"]],
            ["片段号", "路段", "车道", "起始米数", "start_m", "终止米数"],
            "重复映射",
        ),
        ([["A", "S", "L", "x", "100"]], HEADER, "不是有效米数"),
        ([["A", "S", "L", "100", "100"]], HEADER, "必须小于"),
        ([["A", "S", "L", "150", "100"]], HEADER, "必须小于"),
        ([["A", "S", "L", "-1", "100"]], HEADER, "不是有效米数"),
        ([["A", "", "L", "0", "100"]], HEADER, "路段不能为空"),
        ([["", "S", "L", "0", "100"]], HEADER, "片段号不能为空"),
        ([["A B", "S", "L", "0", "100"]], HEADER, "不能包含空白"),
        (
            [["A", "S", "L", "0", "100"], ["A", "S", "L", "200", "300"]],
            HEADER,
            "重复",
        ),
    ],
)
def test_csv_validation_rejects_whole_batch(client, app, rows, header, message):
    response = upload(client, rows, header)
    assert response.status_code == 400
    assert message in response.get_data(as_text=True)

    conn = connect(app.config["DATABASE"])
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM segments").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"] == 0
    finally:
        conn.close()


def test_empty_file_and_unknown_encoding_rejected(client, app):
    response = client.post(
        "/import",
        data={"csrf_token": csrf(client), "file": (io.BytesIO(b""), "empty.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert "CSV 文件为空" in response.get_data(as_text=True)

    response = client.post(
        "/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(b"\xff\xfe\xff\xfe"), "bad.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert "编码" in response.get_data(as_text=True)


def test_header_aliases_and_column_order_are_accepted(client, app):
    header = ["lane", "end_m", "唯一片段号", "start_m", "路段"]
    rows = [["L", "100", "A", "0", "S"]]
    response = upload(client, rows, header)
    assert response.status_code == 200
    assert [r[0] for r in download_rows(client)[1:]] == ["A"]


def test_post_without_csrf_token_is_rejected(client, app):
    response = client.post(
        "/import",
        data={"file": (io.BytesIO(csv_bytes(SAMPLE)), "x.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert "令牌" in response.get_data(as_text=True)


def test_stale_page_state_is_rejected(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    uid = pair_rows(app)[0]["pair_uid"]
    decide(client, uid, "confirm")
    response = decide(client, uid, "confirm", expected_state="pending")
    assert "过期" in response.get_data(as_text=True)
    assert pair_rows(app)[0]["state"] == "confirmed"


def test_revoke_returns_pair_to_pending_and_blocks_download(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    uid = pair_rows(app)[0]["pair_uid"]
    decide(client, uid, "confirm")
    assert sorted(r[0] for r in download_rows(client)[1:]) == ["A", "B"]
    decide(client, uid, "revoke", expected_state="confirmed")
    assert pair_rows(app)[0]["state"] == "pending"
    assert [r[0] for r in download_rows(client)[1:]] == []


def test_sample_import_button_works(client, app):
    token = csrf(client)
    response = client.post(
        "/sample/import", data={"csrf_token": token}, follow_redirects=True
    )
    assert response.status_code == 200
    assert "批次 #1" in response.get_data(as_text=True)
    assert len(pair_rows(app)) == 3


def test_unknown_pair_action_rejected(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
        ],
    )
    uid = pair_rows(app)[0]["pair_uid"]
    response = decide(client, uid, "delete")
    assert "未知操作" in response.get_data(as_text=True)
    assert pair_rows(app)[0]["state"] == "pending"


def test_bom_and_gb18030_encodings_accepted(client, app):
    content = "片段号,路段,车道,起始米数,终止米数\nA,城南段,上行,0,100\n"
    response = client.post(
        "/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(b"\xef\xbb\xbf" + content.encode("utf-8")), "bom.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200

    gb = "片段号,路段,车道,起始米数,终止米数\nB,城南段,上行,50,150\n".encode("gb18030")
    response = client.post(
        "/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(gb), "gb.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    pairs = pair_rows(app)
    assert [(p["a_no"], p["b_no"], p["overlap_m"]) for p in pairs] == [("A", "B", "50")]


def test_header_only_file_is_rejected(client, app):
    response = client.post(
        "/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(csv_bytes([])), "only-header.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert "没有有效数据行" in response.get_data(as_text=True)


def test_moving_segment_to_other_section_removes_pair(client, app):
    upload(
        client,
        [
            ["A", "S1", "L", "0", "100"],
            ["B", "S1", "L", "50", "150"],
            ["C", "S2", "L", "0", "100"],
        ],
    )
    assert len(pair_rows(app)) == 1
    upload(client, [["A", "S2", "L", "0", "100"]])
    pairs = pair_rows(app)
    assert [(p["a_no"], p["b_no"]) for p in pairs] == [("A", "C")]
    assert sorted(r[0] for r in download_rows(client)[1:]) == ["B"]


def test_zero_length_and_bad_mileage_forms_rejected(client, app):
    for bad in ("1e3", "1,000", " 100m", "100.0001"):
        response = upload(client, [["A", "S", "L", bad, "200"]])
        assert response.status_code == 400, bad
        assert "不是有效米数" in response.get_data(as_text=True), bad


def test_correction_keeps_unrelated_decisions_and_reports_batch_counts(client, app):
    upload(
        client,
        [
            ["A", "S", "L", "0", "100"],
            ["B", "S", "L", "50", "150"],
            ["C", "T", "L", "0", "100"],
            ["D", "T", "L", "50", "150"],
        ],
    )
    by_pair = {(p["a_no"], p["b_no"]): p for p in pair_rows(app)}
    decide(client, by_pair[("A", "B")]["pair_uid"], "confirm")
    decide(client, by_pair[("C", "D")]["pair_uid"], "confirm")
    response = upload(client, [["A", "S", "L", "0", "100.5"]])
    html = response.get_data(as_text=True)
    assert "移除旧重叠对" in html
    batch = None
    conn = connect(app.config["DATABASE"])
    try:
        batch = dict(conn.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 1").fetchone())
        items = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM batch_items WHERE batch_id = ?", (batch["id"],)
            )
        ]
    finally:
        conn.close()
    assert batch["corrected"] == 1 and batch["unchanged"] == 0
    assert batch["pairs_created"] == 1 and batch["pairs_removed"] == 1
    assert batch["decisions_voided"] == 1
    assert items[0]["status"] == "corrected"
    assert "起始米数" not in items[0]["detail"]
    assert "终止米数 100 → 100.5" in items[0]["detail"]
