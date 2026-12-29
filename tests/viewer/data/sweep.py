"""A made-up survey, with a shared channel and a hole in the trace."""

from psycopg import Connection

SNAPSHOT = "00000000-0000-4000-8000-000000000001"
PAGER = "00000000-0000-4000-8000-000000000002"


def fill(pg: Connection) -> None:
    """Two main signals, one additional find and one repeat from a second scan."""
    with pg.transaction():
        pg.execute("SET LOCAL search_path=viewer_derived,public")
        pg.execute(
            """INSERT INTO sweep(id,low_hz,cell_hz,radios,main_visits,sensitive_visits,main,sensitive,additional)
            VALUES (%s,148000000,4000000,ARRAY['EX-A','EX-B','EX-C'],3,2,2,2,1)""",
            (SNAPSHOT,),
        )
        pg.execute(
            """INSERT INTO sweep_cell VALUES
            (%(id)s,0,array_fill(4::real,ARRAY[64])||ARRAY[19::real]||array_fill(3::real,ARRAY[63]),
                array_fill(0,ARRAY[64])||ARRAY[2]||array_fill(0,ARRAY[63])),
            (%(id)s,1,array_fill(NULL::real,ARRAY[128]),array_fill(0,ARRAY[128])),
            (%(id)s,2,array_fill(6::real,ARRAY[128]),ARRAY[1]||array_fill(0,ARRAY[127]))""",
            {"id": SNAPSHOT},
        )
        pg.execute(
            """INSERT INTO sweep_signal(sweep,position,key,scan,additional,hz,width_hz,type,band,confidence,
            method,checked,first_t,last_t,heard,covered,duty,levels,hidden) VALUES
            (%(id)s,1,%(pager)s,'main',false,150000000,12000,'EX pager','Test band','decoded',
             'Decoder lock',NULL,'2025-01-01T09:00Z','2025-01-01T11:00Z',2,3,0.25,'{"EX-A":19,"EX-B":11}',false),
            (%(id)s,2,gen_random_uuid(),'sensitive',false,150000000,11000,'EX pager repeat','Test band','likely',
             'A nearby tone',NULL,'2025-01-01T09:00Z','2025-01-01T09:00Z',1,2,0.1,'{"EX-C":8}',false),
            (%(id)s,3,gen_random_uuid(),'sensitive',true,150025000,4000,'EX mesh','Test band','measured',
             'Pulse shape','failed','2025-01-01T10:00Z','2025-01-01T10:00Z',1,2,NULL,'{"EX-C":9}',false),
            (%(id)s,4,gen_random_uuid(),'main',false,156000000,NULL,'Unidentified',NULL,'unknown',
             NULL,NULL,'2025-01-01T09:00Z','2025-01-01T09:00Z',1,NULL,NULL,'{"EX-B":null}',true)""",
            {"id": SNAPSHOT, "pager": PAGER},
        )
        pg.execute(
            """INSERT INTO sweep_hearing(sweep,signal,visit,at,radio,stage,seconds,hz,level_db,duty) VALUES
            (%(id)s,%(pager)s,1,'2025-01-01T09:00Z','EX-B','short',10,150002000,11,0.1),
            (%(id)s,%(pager)s,2,'2025-01-01T11:00Z','EX-A','long',60,150000000,19,0.25)""",
            {"id": SNAPSHOT, "pager": PAGER},
        )
        pg.execute(
            """INSERT INTO sweep_pair VALUES (%s,150000000,'EX-A','EX-B',-2.5,8)""", (SNAPSHOT,)
        )
        pg.execute(
            """INSERT INTO sweep_plan(sweep,position,centre_hz,radio,stage,planned,done) VALUES
            (%(id)s,1,150000000,'EX-A','long',3,1),(%(id)s,2,154000000,'EX-B','long',2,0)""",
            {"id": SNAPSHOT},
        )
        pg.execute(
            """UPDATE sweep_plan SET start_t='2025-01-01T09:00Z'
            WHERE sweep=%s AND position=2""",
            (SNAPSHOT,),
        )
        pg.execute(
            """INSERT INTO sweep_source(sweep,position,state,samples_present,rate_hz)
            VALUES (%s,2,'complete',true,4000000)""",
            (SNAPSHOT,),
        )
        pg.execute(
            """INSERT INTO sweep_observation VALUES
            (%(id)s,1,2,%(pager)s,150002000,false,
            '{"type":"EX pager","certainty":"measured","disputed":true,"examined":true,
            "doubt":null,"capped":false,"hz":150002000,"snr_db":11,"bursts":2,"duty":0.1,
            "measurements":null,"rivals":["EX pulse"],"findings":[{"detector":"invented",
            "type":"EX pulse","score":0.7,"failed":false,"certainty":"measured"}]}')""",
            {"id": SNAPSHOT, "pager": PAGER},
        )
