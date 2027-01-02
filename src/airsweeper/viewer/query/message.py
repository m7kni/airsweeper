"""Message lists use the same event kinds and reader evidence in Search and on their own screen."""

from typing import LiteralString

GROUPS = ("messages", "pages", "batches", "reports")

# The loader calls every row without a document a frame. A page with an address is still
# a page, while the batch reader only checks words and does not infer a page.
_PAGER: LiteralString = (
    """e.protocol_id IN (SELECT id FROM protocol WHERE name IN ('pocsag','flex','ermes'))"""
)
# A decoder can return only spaces. The importer classifies it as a message but keeps no document.
_DOCUMENT: LiteralString = (
    "EXISTS (SELECT FROM document d WHERE d.event_id=e.id AND d.part='message')"
)
# listen_store._item takes frame_type from the reader's type. listen_fill.sql keeps
# that field in place too. Ask the JSON index for all possible text headers at once,
# then let _DMR decide. The reader can put the fields at either level.
_HEADER = """@.type == "text" || @.type == "defined short data" || @.type == "UDT" ||
    @.application == "Hytera text" || @.application == "ETSI text" ||
    @.application == "Vertex text" || @.application == "TMS" """
HEADERS = f"""fields IS NOT NULL AND fields @@
    '({_HEADER.replace("@", "$")} || {_HEADER.replace("@", "$.decoded")})'"""

# Only headers that name a text format, or a reader that identified a text service. An
# unidentified packet with missing blocks might be a fix, a registration or something else.
_DMR: LiteralString = """e.protocol_id IN (SELECT id FROM protocol WHERE name IN ('dmr','dmr-data'))
    AND (e.frame_type='text' OR EXISTS (SELECT FROM (VALUES (e.fields),(e.fields->'decoded')) f(v)
        WHERE v->>'application' IN ('Hytera text','ETSI text','Vertex text')
            OR (v->>'application'='TMS' AND coalesce(v->>'message_type','0')='0'
                AND v->>'acknowledgement' IS DISTINCT FROM 'true')
            OR (e.frame_type='defined short data' AND v->>'defined_format' ~ '^([1-9]|1[0-9]|2[0-4])$')
            OR (e.frame_type='UDT' AND v->>'udt_format' IN ('2','3','4','7','10'))))"""
_TEXT: LiteralString = """e.kind='message' AND NOT EXISTS (SELECT FROM protocol p
    WHERE p.id=e.protocol_id AND p.name IN ('pocsag-512-batch','ax25','il2p','fx25','aprs',
    'ais','acars','vdl2','vdl-2','ads-b','adsb','mode-s'))"""

# Kinds, required protocols (empty for any), and the remaining evidence.
CONDITIONS: dict[str, tuple[tuple[str, ...], tuple[str, ...], LiteralString]] = {
    "messages": (
        ("message", "frame"),
        (),
        f"""(({_TEXT} AND ({_PAGER} IS NOT TRUE OR {_DOCUMENT})) OR (e.kind='frame' AND {_DMR}))""",
    ),
    "reports": (
        ("message", "frame", "signal"),
        (
            "aprs",
            "acars",
            "vdl2",
            "vdl-2",
            "lora",
            "lorawan",
            "meshcore",
            "meshtastic",
            "rs41",
            "dfm",
            "m10",
            "m20",
            "sat-telemetry",
            "orbcomm",
            "inmarsat-c",
            "inmarsat-aero-600",
            "inmarsat-aero-1200",
            "inmarsat-aero-10500",
            "inmarsat-aero-8400",
            "iridium",
            "lrpt",
            "hrpt",
            "dab",
            "rds",
            "gsm",
            "dvb-t",
            "dvb-t2",
            "dvbt-tps",
            "dvbt2-l1",
            "ble-adv",
            "dect",
            "ieee802154",
            "ramses2",
            "zwave",
            "knx-rf",
            "enocean",
            "e9ca",
            "x3d",
            "mains-energy",
        ),
        "e.kind IN ('message','frame','signal')",
    ),
    "pages": (
        ("frame", "message"),
        ("pocsag", "flex", "ermes"),
        f"""(e.kind IN ('frame','message') AND NOT {_DOCUMENT} AND EXISTS (
        SELECT FROM (VALUES (e.fields),(e.fields->'decoded')) f(v)
        WHERE nullif(btrim(v->>'address'),'') IS NOT NULL
            OR nullif(btrim(v->>'local_address'),'') IS NOT NULL
            OR nullif(btrim(v->>'initial_address'),'') IS NOT NULL
            OR jsonb_typeof(v->'messages')='array' AND jsonb_array_length(v->'messages')>0))""",
    ),
    "batches": (("frame",), ("pocsag-512-batch",), "e.kind='frame'"),
}
