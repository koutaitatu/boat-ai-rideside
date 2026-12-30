#!/usr/bin/env python3
"""Read-only per-column diagnosis for official K history."""
import json, os, sys
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import psycopg
from psycopg.rows import tuple_row

COLUMNS = ("race_date","venue_code","race_no","boat_no","racer_number","racer_name","course_no","finish","motor_number","boat_number","exhibition_time","start_timing","source","collected_at")
PK_NAMES = ("race_date","venue_code","race_no","boat_no","racer_number")
PK_IDX = tuple(COLUMNS.index(k) for k in PK_NAMES)

def ssl_url(url):
    p=urlsplit(url)
    if not (p.hostname or "").lower().endswith(".pooler.supabase.com"):
        raise ValueError("Supabase shared pooler hostname required")
    q=[(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if k.lower() not in {"sslmode","hostaddr"}]
    q.append(("sslmode","require"))
    return urlunsplit((p.scheme,p.netloc,p.path,urlencode(q),p.fragment))

def days(a,b):
    d=date(int(a[:4]),int(a[4:6]),int(a[6:8])); e=date(int(b[:4]),int(b[4:6]),int(b[6:8]))
    while d<=e:
        yield d.strftime("%Y%m%d"); d+=timedelta(days=1)

def main():
    a=os.getenv("OLD_SUPABASE_DATABASE_URL","").strip()
    b=os.getenv("DATABASE_URL","").strip()
    if not a or not b or a==b:
        print("ERROR: distinct source and target URLs required",file=sys.stderr); return 2
    totals={"days":0,"source_rows":0,"target_rows":0,"missing_keys":0,"target_only_keys":0,"mismatched_rows":0}
    cols={k:0 for k in COLUMNS}
    samples=[]
    course_samples=[]
    classes={"name_whitespace_only":0,"start_timing_format_only":0,"metadata_only":0,"course_no_diff":0,"other_data_diff":0,"multiple_data_diff":0}
    with psycopg.connect(ssl_url(a),row_factory=tuple_row) as src, psycopg.connect(ssl_url(b),row_factory=tuple_row) as dst:
        for day in days("20251220","20261231"):
            sql="SELECT "+", ".join(COLUMNS)+" FROM official_k_results WHERE race_date=%s ORDER BY race_date,venue_code,race_no,boat_no,racer_number"
            with src.transaction():
                src.execute("SET TRANSACTION READ ONLY")
                sr=src.execute(sql,(day,)).fetchall()
            with dst.transaction():
                dr=dst.execute(sql,(day,)).fetchall()
            sm={tuple(r[i] for i in PK_IDX):r for r in sr}
            dm={tuple(r[i] for i in PK_IDX):r for r in dr}
            missing=len(sm.keys()-dm.keys()); only=len(dm.keys()-sm.keys())
            mism=0
            for key in sm.keys() & dm.keys():
                diff=[COLUMNS[i] for i,(x,y) in enumerate(zip(sm[key],dm[key])) if x!=y]
                if diff:
                    mism+=1
                    for c in diff: cols[c]+=1
                    data_cols={"racer_name","course_no","finish","motor_number","boat_number","exhibition_time","start_timing"}
                    changed_data=set(diff) & data_cols
                    normalized_name=("".join(str(sm[key][COLUMNS.index("racer_name")]).split()) ==
                                     "".join(str(dm[key][COLUMNS.index("racer_name")]).split()))
                    def decimal_value(value):
                        try: return Decimal(str(value))
                        except (InvalidOperation, ValueError): return None
                    st_src=decimal_value(sm[key][COLUMNS.index("start_timing")])
                    st_dst=decimal_value(dm[key][COLUMNS.index("start_timing")])
                    normalized_st=(st_src is not None and st_dst is not None and st_src==st_dst)
                    remaining=set(diff)
                    if "racer_name" in remaining and normalized_name: remaining.remove("racer_name")
                    if "start_timing" in remaining and normalized_st: remaining.remove("start_timing")
                    if remaining and remaining <= {"source","collected_at"}:
                        classes["metadata_only"]+=1
                    elif not remaining and "racer_name" in diff:
                        classes["name_whitespace_only"]+=1
                    elif not remaining and "start_timing" in diff:
                        classes["start_timing_format_only"]+=1
                    elif "course_no" in remaining:
                        classes["course_no_diff"]+=1
                    elif len(changed_data)>1:
                        classes["multiple_data_diff"]+=1
                    elif changed_data:
                        classes["other_data_diff"]+=1
                    else:
                        classes["metadata_only"]+=1
                    if len(samples)<12:
                        samples.append({"key":[str(x) for x in key],"different_columns":diff})
                    if "course_no" in diff and len(course_samples)<100:
                        course_samples.append({"key":[str(x) for x in key],"source_course_no":sm[key][COLUMNS.index("course_no")],"target_course_no":dm[key][COLUMNS.index("course_no")],"source_racer_name":sm[key][COLUMNS.index("racer_name")],"target_racer_name":dm[key][COLUMNS.index("racer_name")],"source_start_timing":str(sm[key][COLUMNS.index("start_timing")]),"target_start_timing":str(dm[key][COLUMNS.index("start_timing")])})
            totals["days"]+=1; totals["source_rows"]+=len(sr); totals["target_rows"]+=len(dr)
            totals["missing_keys"]+=missing; totals["target_only_keys"]+=only; totals["mismatched_rows"]+=mism
            if missing or only or mism:
                print("DAY "+json.dumps({"date":day,"source":len(sr),"target":len(dr),"missing":missing,"target_only":only,"mismatched":mism}))
    print("COLUMN_MISMATCH_COUNTS "+json.dumps(cols,ensure_ascii=False))
    print("MISMATCH_CLASSIFICATION "+json.dumps(classes,ensure_ascii=False))
    print("TOTALS "+json.dumps(totals,ensure_ascii=False))
    print("SAMPLES "+json.dumps(samples,ensure_ascii=False))
    print("COURSE_NO_SAMPLES "+json.dumps(course_samples,ensure_ascii=False))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
