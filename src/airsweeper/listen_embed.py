"""One text-only sender and one durable spending limit for the search copy."""

import hashlib
import http.client
import importlib
import json
import math
import re
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from airsweeper import listen_service_metrics as service_metrics
from airsweeper import telemetry
from airsweeper.listen_search import activity

MODEL = "text-embedding-3-large"
DIMENSIONS = 1024
PRICE = Decimal("0.13")
LIMIT = Decimal(10)
LOCK = 119323302
SPEND = """SELECT coalesce(sum(dollars),0),
    coalesce(sum(tokens) FILTER(WHERE day=(statement_timestamp() AT TIME ZONE 'UTC')::date),0),statement_timestamp()
    FROM radio.budget"""
_CONTROL = "SELECT enabled,speech,allowed,daily,revision,gateway FROM radio.embedding_control"
_COMMON = frozenset(
    """and are can for from have in is it of on please that the there this to will with you
    by at near go bring attend contact ring call send urgent help report return respond now
    needs need pick deliver check request come get collect has was were been about into access""".split()  # noqa: SIM905 - keep the vocabulary readable
)
_TEST = re.compile(
    r"\b(?:tests?|testing|testpage|testcall|testmessage|testalarm|proving|testbed|heartbeat|selftest)\b",
    re.IGNORECASE,
)
# Reject the whole text, including any words around a fix or contact details.
_CONTACT = re.compile(
    r"@|://|\b(?:www\.|mailto:|[\w-]+\.(?:co\.uk|com|org|net|uk|example|[a-z]{2,}(?=/))\b)"
    r"|\bdot (?:com|org|net|co uk)\b",
    re.IGNORECASE,
)
# A pager may use a slash for a date, dots without spaces or a short routing
# code. In speech keep ambiguous forms private except for common radio
# reports and channel, flight level and flight prefixes. Always check the
# whole text for position cues, including longer locators, below.
_SPOKEN = re.compile(
    r"\b[\w-]+\.[a-z]{2,}\b|\b(?!(?:10/4|5/9)\b)\d{1,2}\s*/\s*\d{1,3}\b"
    r"|\b(?!CH|FL|BA)[A-R]{2}\d{2}\b|\b[HJNOST][A-HJ-Z]\s*\d{4}\b",
    re.IGNORECASE,
)
_POSITION = re.compile(
    r"""
    \b(?:latitude|longitude|easting|northing|coordinates?|grid\s*(?:ref(?:erence)?|square)|locator)\b
    | \b(?:lat|long?|grid|gps|position|location)\s*[:=]?\s*[+-]?\d
    # Pairs, including signed decimals and compass directions. Do not read a time as a pair.
    | (?<![\w.:])[+-]?\d{1,2}(?:\.\d+)?\s*[,;]\s*[+-]?\d{1,3}(?:\.\d+)?(?![\d:]|\.\d)
    | (?<![\w.])[+-]?\d{1,2}\.\d+[\s/]+[+-]?\d{1,3}(?:\.\d+)?\b
    | \b\d{1,2}\s*/\s*(?:[+-]\d|\d{1,3}\.\d)
    | \b(?:gps|grid|position|location)\b\s*[:=]?\s*[A-Z]{2}\s*\d
    | \b(?:north|south|[NS])\s*\d.{0,32}?(?:east|west|[EW])\s*\d
    | \d\s*(?:N(?:orth)?|S(?:outh)?)\b.{0,40}?\d\s*(?:E(?:ast)?|W(?:est)?)\b
    | \b\d{4}\.\d+[ns].{0,16}\d{5}\.\d+[ew]\b
    | \b\d{5,6}\s*[,/]\s*\d{5,6}\b
    | ///\w+\.\w+\.\w+ | maps?\. | /maps\b | w3w\. | what3words
    # Degrees and minutes, written or spoken.
    | °\s*\d | (?:°|\bdeg(?:rees?)?\b)\s*(?:\w+[\s.]+){0,4}\w+\s*(?:min(?:utes?)?\b|['\u2032])
    | \d+\s*°\s*[NS]\b.{0,32}?\d+\s*°\s*[EW]\b
    # Maidenhead locators, British grid references and military grids.
    | \b[A-R]{2}\d{2}[A-X]{2}(?:\d{2})?\b
    | \b[HJNOST][A-HJ-Z]\s*\d{2}\s+\d{2}\b
    | \b(?:\d{1,2}[A-Z]\s*)?[A-Z]{2}\s*\d{3,5}\s*\d{3,5}\b
    """,
    re.IGNORECASE | re.VERBOSE,
)
# Six identical words or four consecutive copies of a short phrase.
_REPEAT = re.compile(r"(?:^| )(?:(\S+ )\1{5}|((?:\S+ ){2,16})\2{3})")


def prose(text: str) -> bool:
    """Four words, including a common English word or request. Numbers can occur anywhere."""
    if (
        not 1 <= len(text) <= 4096
        or _TEST.search(text)
        or _CONTACT.search(text)
        or _POSITION.search(text)
        or "°" in text
    ):
        return False
    words = re.findall(r"\b[a-z]{2,}\b", text.lower())
    return len(words) >= 4 and not _COMMON.isdisjoint(words)


# Unknown digital privacy needs more evidence than a word count. Use a small
# English vocabulary so that arbitrary syllables do not count as real words.
_ACTION = frozenset(
    """acknowledge advise arrive arrived ask attend bring call calling change check clear
    cleared close collect come confirm contact continue copy deliver done drive drop expect find
    follow get give go going got hear help hold keep know leave let listen look make meet move
    need needs open pass pick proceed read ready receive received repeat report request respond
    return ring run say see send sent show speak stand start stay stop take tell thank think try
    turn understand wait want work working""".split()  # noqa: SIM905 - keep the vocabulary readable
)
_LINK = {"am", "is", "are", "was", "were", "have", "has"}
_ENGLISH = (
    _COMMON
    | _ACTION
    | _LINK
    | frozenset(
        """a again all am an any as away be before but car channel do down end every fine fire first
        gate good had he here how i if just last left like me more morning my next no not off ok okay
        one or our out over radio right road she site smoke so some station still team thanks then
        they time up us vehicle very way we well what when where who yes your""".split()  # noqa: SIM905 - keep the vocabulary readable
    )
)


def _legible(text: str) -> bool:
    """Require short sentences with distinct English words and reject loops across sentences."""
    if not re.fullmatch(r"[\w\s.,:!?'+/\u2019()-]+", text):
        return False
    words = re.findall(r"\w+", text.casefold())
    if re.search(r"(?:^| )((?:\S+ ){1,24})\1", " ".join(words) + " "):
        return False
    for sentence in re.split(r"[.!?]+(?:\s+|$)", text.strip()):
        if not sentence:
            continue
        terms = re.findall(r"\w+", sentence.casefold())
        known = _ENGLISH.intersection(terms)
        if len(terms) > 24 or len(known) < 3 or len(known) * 2 < len(terms):
            return False
        if known.isdisjoint(_ACTION) and (known.isdisjoint(_LINK) or not known - _COMMON - _LINK):
            return False
    return True


def speech(text: str) -> bool:
    """Count numbers as words, including a single time, frequency or hyphenated call sign."""
    if (
        not 1 <= len(text) <= 4096
        or _CONTACT.search(text)
        or _SPOKEN.search(text)
        or _POSITION.search(text)
    ):
        return False
    words = re.findall(r"[^\W_]+(?:['\u2019:.+-][^\W_]+)*", text.casefold())
    return len(words) >= 3 and not _REPEAT.search(" ".join(words) + " ")


def _local_text(text: str) -> bool:
    """Keep empty, self-test and repeated noise out without filtering local content away."""
    if not 1 <= len(text) <= 4096 or not text.strip() or _TEST.search(text):
        return False
    words = re.findall(r"\w+", text.casefold())
    return bool(words) and not _REPEAT.search(" ".join(words) + " ")


def safe(row, *, local=False):
    """Check the source and text, relaxing only disclosure filters for a local endpoint."""
    from airsweeper.viewer import content

    fields = row["fields"] or {}
    reading = row["field"] == "Transcript"
    unknown = False
    for level in (fields, fields.get("decoded"), fields.get("facts")):
        if not isinstance(level, dict):
            continue
        privacy = level.get("privacy", "clear")
        if (
            level.get("encrypted")
            or level.get("protected")
            or privacy not in ("clear", "unknown", None)
            or (
                not local
                and {"latitude", "longitude", "position", "position_format", "lat", "lon"}
                & level.keys()
            )
        ):
            return False
        if reading and privacy != "clear":
            unknown = True
    allowed = _local_text if local else speech if reading else prose
    text = row["text"]
    return (
        allowed(text)
        and (local or not unknown or _legible(text))
        and content.words(row, text) == text
    )


def source(speech, *, by_recording=False, local=False):
    """SQL shared by the loader, the estimate, the pre-send check and retrieval."""
    from airsweeper.viewer import content

    # Strip only the leading pager time and routing digit. Never take a joined transcript.
    texts = """SELECT regexp_replace(d.text,'^[0-9]{1,2}:[0-9]{2}(-[0-9]{1,2})? +','') AS text,
        'Message' AS field WHERE e.kind='message' AND d.part='message' AND e.checked='passed'"""
    if speech:
        # This fragment has both positional and named callers. Substitute
        # only the shared numeric constant, never a request parameter.
        short = content.SHORT_CALL % content.SHORT_PARAMS
        texts += f""" UNION ALL SELECT t.text,'Transcript' FROM radio.transcript t
            WHERE e.kind='call' AND c.status IN ('audio','ok') AND d.part='transcript'
            AND ({short}) IS NOT TRUE
            AND t.event_key=e.event_key AND t.state='done'"""
    if by_recording:
        # Restrict the events before joining protocols across the entire archive.
        rows = """radio.recording r CROSS JOIN LATERAL (SELECT * FROM radio.event
            WHERE recording_id=r.id AND kind IN ('message','call') OFFSET 0) e
            JOIN radio.document d ON d.event_id=e.id"""
    else:
        # A join on the monthly view reads every frame. Look up one event at a time, and only
        # the two kinds that have a text above.
        rows = """radio.document d CROSS JOIN LATERAL (SELECT * FROM radio.event
                WHERE id=d.event_id AND kind IN ('message','call') OFFSET 0) e
            JOIN radio.recording r ON r.id=e.recording_id"""
    positions = (
        "" if local else "AND NOT EXISTS(SELECT FROM radio.position o WHERE o.event_id=e.id)"
    )
    return f"""FROM {rows} JOIN radio.protocol p ON p.id=e.protocol_id
        LEFT JOIN radio.call c ON c.event_id=e.id CROSS JOIN LATERAL ({texts}) a
        CROSS JOIN LATERAL (SELECT sha256(convert_to(a.text,'UTF8')) AS digest) h
        WHERE NOT {content.ENCRYPTED} {positions} AND length(a.text) <= 4096"""


def tokens(text, encoding="cl100k_base"):
    return len(importlib.import_module("tiktoken").get_encoding(encoding).encode_ordinary(text))


def count_tokens(text, price, encoding="cl100k_base"):
    """Budget one unit per UTF-8 byte locally, without fetching tokenizer data."""
    return tokens(text, encoding) if price else len(text.encode())


def gateway(settings):
    """Bind the owner's choice to this destination without publishing its address."""
    destination = settings["address"]
    if not Decimal(str(settings["price_per_million"])):
        destination = json.dumps([destination, settings["model"], settings["dimensions"]])
    return hashlib.sha256(destination.encode()).hexdigest()


def validate_address(settings):
    url = urlsplit(settings["address"])
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.query
        or url.fragment
        or url.username is not None
        or url.port == 0
    ):
        raise ValueError("invalid endpoint")


def validate(settings):
    validate_address(settings)
    price = Decimal(str(settings["price_per_million"]))
    if (
        type(settings["dimensions"]) is not int
        or type(settings["tokens_per_day"]) is not int
        or not 1 <= settings["dimensions"] <= 16000
        or settings["tokens_per_day"] <= 0
        or not price.is_finite()
        or price < 0
    ):
        raise ValueError("invalid embedding limits")
    if not price:
        from airsweeper.viewer.webhook import destination

        destination(settings["address"])
        model = settings["model"]
        if (
            not isinstance(model, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model)
            or model == MODEL
            or settings["dimensions"] not in (512, 768, 1024)
            or settings.get("headers")
            or "encoding" in settings
        ):
            raise ValueError("invalid local embedding settings")
        return Decimal(0)
    if (settings.get("viewer") or settings["model"] == MODEL) and (
        settings["model"] != MODEL
        or settings["dimensions"] != DIMENSIONS
        or price != PRICE
        or settings.get("encoding", "cl100k_base") != "cl100k_base"
        or (settings.get("viewer") and settings.get("headers"))
    ):
        raise ValueError("invalid viewer embedding settings")
    return price / 1000000


class EmbeddingRejectedError(ValueError):
    """The gateway temporarily refused the request, rather than losing the reply."""


def request(settings, texts):
    url = urlsplit(settings["address"])
    validate_address(settings)
    with service_metrics.post("embed"):
        return _request(url, settings, texts)


def _request(url, settings, texts):
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=60)
    response = None
    try:
        conn.request(
            "POST",
            url.path.rstrip("/") + "/embeddings",
            json.dumps(
                {
                    "model": settings["model"],
                    "dimensions": settings["dimensions"],
                    "input": texts,
                }
            ),
            {"Content-Type": "application/json", **settings.get("headers", {})},
        )
        response = conn.getresponse()
        if response.status in (429, 503):
            raise EmbeddingRejectedError("embedding request failed")
        if response.status != 200:
            raise ValueError("embedding request failed")
        rows = sorted(json.loads(response.read(8 * 1024 * 1024))["data"], key=lambda r: r["index"])
        if len(rows) != len(texts):
            raise ValueError("missing vectors")
        for i, row in enumerate(rows):
            values = row["embedding"]
            if (
                row["index"] != i
                or len(values) != settings["dimensions"]
                or not all(
                    type(v) in (int, float) and math.isfinite(v) and abs(v) <= 65504 for v in values
                )
                or not any(abs(v) >= 0.00000006 for v in values)
            ):
                raise ValueError("invalid vector")
        return [v["embedding"] for v in rows]
    finally:
        if response is not None:
            service_metrics.response_status(response.status)
        conn.close()


class Refused(ValueError):
    """The owner, the current source or the allowance ruled out this request."""


def _policy(pg, settings, revision=None):
    enabled, speech, allowed, daily, current, destination = pg.execute(_CONTROL).fetchone()
    limit = settings["tokens_per_day"]
    if current == 0 and not settings.get("viewer"):
        # A standalone listener still requires --execute, and sends only messages.
        return False, None, limit
    if (
        not enabled
        or not settings.get("viewer")
        or gateway(settings) != destination
        or (revision is not None and revision != current)
    ):
        raise Refused("Meaning search is off or the settings changed.")
    return speech, allowed, min(limit, daily)


_COLUMNS = "e.id,a.text,a.field,p.name,e.fields,r.path,c.mp3,h.digest"


def _passages(speech, allowed, *, local=False):
    sql = source(speech, local=local)
    params = []
    if allowed is not None:
        sql += " AND p.name=ANY(%s::text[])"
        params.append(allowed)
    return sql, params


def _eligible(pg, rows, sql, params, *, include_speech, local=False):
    """Find one safe source per digest. A different event can carry different private fields."""
    from psycopg.rows import dict_row

    retry = set()
    for row in rows:
        if safe(row, local=local):
            yield row
        elif row["copies"] > 1 and (
            (local and _local_text(row["text"]))
            or prose(row["text"])
            or (include_speech and speech(row["text"]))
        ):
            retry.add(row["digest"])
    if not retry:
        return

    # Only revisit failed representatives in this batch. Even if every event
    # has the same text, hold at most one fetch and a batch of digest keys.
    with pg.transaction(), pg.cursor("copies", row_factory=dict_row) as copies:
        copies.itersize = 64
        copies.execute(
            f"SELECT {_COLUMNS} {sql} AND h.digest=ANY(%s::bytea[])".encode(),
            (*params, list(retry)),
        )
        for row in copies:
            if row["digest"] in retry and safe(row, local=local):
                retry.remove(row["digest"])
                yield row
                if not retry:
                    break


def _live(pg, speech, allowed, passages, *, local=False):
    """Re-read only the requested event and digest pairs, even for multi-model calls."""
    from psycopg.rows import dict_row

    sql, params = _passages(speech, allowed, local=local)
    with pg.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""SELECT DISTINCT ON (e.id,h.digest) {_COLUMNS}
            {sql} AND d.event_id=ANY(%s::bigint[])
            AND (e.id,h.digest) IN (SELECT * FROM unnest(%s::bigint[],%s::bytea[]))""".encode(),
            (*params, list(passages.values()), list(passages.values()), list(passages)),
        )
        return {
            (r["id"], r["digest"]): (r["text"], r["field"]) for r in cur if safe(r, local=local)
        }


def _retry_keys(attempt):
    # The ledger is insert-only. Give each rejection receipt and its one allowed
    # retry distinct keys outside the UTF-8 text namespace. Never move the vector.
    digest = hashlib.sha256(b"\xff" + attempt.bytes).digest()
    return UUID(bytes=digest[:16]), UUID(bytes=digest[16:])


def _next_attempt(pg, model, attempt):
    """Follow only confirmed rejections, under the same lock as the new charge."""
    while True:
        receipt, retry = _retry_keys(attempt)
        row = pg.execute(
            """SELECT EXISTS (SELECT FROM radio.embedding_send WHERE model=%s AND text_hash=%s)
            FROM radio.embedding_send WHERE model=%s AND text_hash=%s AND kind='Query rejected'""",
            (model, retry, model, receipt),
        ).fetchone()
        if not row:
            raise Refused("This query was reserved but has no vector.")
        if not row[0]:
            return retry
        attempt = retry


def send(pg, settings, passages, *, query=None, revision=None):
    """Re-read quoted events and reserve once. Return the number written and a query vector."""
    if not pg.autocommit or pg.info.transaction_status:
        raise ValueError("reservations require autocommit")
    rate = validate(settings)
    name, dims = settings["model"], settings["dimensions"]
    with pg.transaction():
        pg.execute("SET LOCAL synchronous_commit=on")
        pg.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        speech, allowed, daily = _policy(pg, settings, revision)
        row = pg.execute(
            "SELECT id FROM radio.embedding_model WHERE name=%s AND dimensions=%s", (name, dims)
        ).fetchone()
        if not row:
            row = pg.execute(
                "INSERT INTO radio.embedding_model(name,dimensions) VALUES(%s,%s) RETURNING id",
                (name, dims),
            ).fetchone()
        model = row[0]
        if query is not None:
            asked = {hashlib.sha256(query.encode()).digest(): (query, "Query")}
        else:
            live = _live(pg, speech, allowed, passages, local=not rate)
            asked = {d: live[e, d] for d, e in passages.items() if (e, d) in live}
            if len(asked) != len(passages):
                raise Refused("The source changed. Check coverage again.")
        keys = {UUID(bytes=d[:16]): v for d, v in asked.items()}
        attempt = next(iter(keys)) if query is not None else None
        known = pg.execute(
            """SELECT k,b.vec::text,s.reserved FROM unnest(%s::uuid[]) k
            LEFT JOIN radio.embedding b ON b.text_hash=k AND b.model=%s
            LEFT JOIN radio.embedding_send s ON s.text_hash=k AND s.model=%s""",
            (list(keys), model, model),
        )
        for key, vec, held in known:
            if vec or held:
                if query is not None:
                    if vec:
                        return 0, vec
                    attempt = _next_attempt(pg, model, key)
                else:
                    del keys[key]
        spent, today, when = pg.execute(SPEND).fetchone()
        selected = {}
        total = 0
        for key, (text, kind) in keys.items():
            n = count_tokens(text, rate, settings.get("encoding", "cl100k_base"))
            if today + total + n <= daily and (not rate or spent + (total + n) * rate <= LIMIT):
                selected[key] = (text, kind, n)
                total += n
        if not selected:
            service_metrics.embedding(0, float(today / daily), float(spent / LIMIT))
            if revision is not None or query is not None:
                raise Refused("The budget is exhausted or the batch has changed.")
            return 0, None
        pg.execute(
            """INSERT INTO radio.budget AS b(day,tokens,dollars)
            VALUES((%s AT TIME ZONE 'UTC')::date,%s,%s)
            ON CONFLICT(day) DO UPDATE SET tokens=b.tokens+excluded.tokens,dollars=b.dollars+excluded.dollars""",
            (when, total, total * rate),
        )
        with pg.cursor() as cur:
            cur.executemany(
                "INSERT INTO radio.embedding_send VALUES(%s,%s,%s,%s,%s,%s)",
                [
                    (model, attempt or key, kind, n, n * rate, when)
                    for key, (_, kind, n) in selected.items()
                ],
            )
    # Charge each committed attempt, including a failure with no vector.
    service_metrics.embedding(
        total, float((today + total) / daily), float((spent + total * rate) / LIMIT)
    )
    # Never retry an uncertain send. A reservation without a vector explains the gap.
    try:
        vectors = request(settings, [v[0] for v in selected.values()])
    except EmbeddingRejectedError:
        if attempt is not None:
            receipt, _ = _retry_keys(attempt)
            pg.execute(
                "INSERT INTO radio.embedding_send VALUES(%s,%s,'Query rejected',0,0,now())",
                (model, receipt),
            )
        raise
    with pg.transaction(), pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO radio.embedding VALUES(%s,%s,%s::halfvec) ON CONFLICT DO NOTHING",
            [
                (key, model, json.dumps(vec, allow_nan=False))
                for key, vec in zip(selected, vectors, strict=True)
            ],
        )
    return len(selected), json.dumps(vectors[0]) if query is not None else None


def embed(pg, settings, execute):
    from psycopg.rows import dict_row

    rate = validate(settings)
    speech, allowed, _ = _policy(pg, settings)
    sources, params = _passages(speech, allowed, local=not rate)
    # PostgreSQL holds the result across the separate commits for each send.
    # Prefer a confirmed clear source when different events carry the same text.
    # Discard both successful and uncertain sends before fetching.
    sql = f"""WITH chosen AS (SELECT id FROM radio.embedding_model WHERE name=%s AND dimensions=%s)
        SELECT DISTINCT ON (h.digest) {_COLUMNS},count(*) OVER (PARTITION BY h.digest) copies
        {sources}
        AND NOT EXISTS (SELECT FROM radio.embedding WHERE model=(SELECT id FROM chosen)
            AND text_hash=left(encode(h.digest,'hex'),32)::uuid)
        AND NOT EXISTS (SELECT FROM radio.embedding_send WHERE model=(SELECT id FROM chosen)
            AND text_hash=left(encode(h.digest,'hex'),32)::uuid)
        ORDER BY h.digest,(e.fields @> '{{"encrypted":false}}') DESC NULLS LAST,a.field DESC,e.id"""
    distinct = count = written = 0
    with telemetry.queued(), pg.cursor("pending", withhold=True, row_factory=dict_row) as cur:
        with pg.transaction():
            cur.execute(sql.encode(), (settings["model"], settings["dimensions"], *params))
        while rows := cur.fetchmany(64):
            with activity("embed") as totals:
                candidates = {}
                for row in _eligible(
                    pg, rows, sources, params, include_speech=speech, local=not rate
                ):
                    candidates[row["digest"]] = row["id"]
                    count += count_tokens(
                        row["text"], rate, settings.get("encoding", "cl100k_base")
                    )
                totals[0] = len(rows)
                distinct += len(candidates)
                if execute and candidates:
                    totals[1], _ = send(pg, settings, candidates)
                    written += totals[1]
        if not distinct:
            with activity("embed"):
                pass
    print(
        "distinct",
        distinct,
        "tokens",
        count,
        "estimated cost",
        format(rate * count, "f"),
        "written",
        written,
        flush=True,
    )
