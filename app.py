from __future__ import annotations
import hashlib, hmac, json, os, time, uuid
from typing import Any, TypedDict
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, Request
from langgraph.graph import END, START, StateGraph

SECRET = os.getenv("TRADEBRIDGE_SHARED_SECRET", "")
TERMS = {"EXW","FCA","FAS","FOB","CFR","CIF","CPT","CIP","DAP","DPU","DDP"}
app = FastAPI(title="TradeBridge Shadow Agents", version="0.2.0")

class State(TypedDict, total=False):
    case: dict[str, Any]
    baseline: dict[str, Any]
    evidence: list[dict[str, Any]]
    agent_stages: list[dict[str, Any]]
    artifacts: dict[str, Any]
    tasks: list[dict[str, Any]]
    trace: list[dict[str, Any]]

def task(code, title, reason, priority="medium"):
    return {"task_id":code,"task":title,"reason":reason,"priority":priority,"status":"pending_human_review"}

def record(s, name, status, summary, artifact, tasks=None):
    stages=list(s.get("agent_stages",[]))
    stages.append({"agent_id":name,"status":status,"summary":summary[:650]})
    artifacts=dict(s.get("artifacts",{})); artifacts[name]=artifact
    todo=list(s.get("tasks",[])); todo.extend(tasks or [])
    trace=list(s.get("trace",[])); trace.append({"sequence":len(trace)+1,"stage":name,"status":status})
    return {"agent_stages":stages,"artifacts":artifacts,"tasks":todo,"trace":trace}

def sources(b):
    rows=b.get("sources") if isinstance(b.get("sources"),list) else []
    out=[]; seen=set()
    for x in rows[:40]:
        if not isinstance(x,dict): continue
        u=x.get("url")
        try: p=urlparse(str(u))
        except Exception: continue
        if p.scheme not in {"http","https"} or not p.hostname or p.username or p.password or u in seen: continue
        seen.add(u)
        out.append({"title":str(x.get("title") or "Source")[:240],"url":u[:1000],
                    "kind":str(x.get("kind") or "source")[:50],
                    "sourceClass":str(x.get("sourceClass") or "")[:50],
                    "verificationStatus":str(x.get("verificationStatus") or "")[:50]})
    return out

def market(s):
    m=s["baseline"].get("marketMetrics") or {}
    status=str(m.get("status") or "not_available"); score=m.get("marketSignalScore")
    todo=[] if score is not None else [task("market-data","Confirm product HS classification and obtain comparable official market data","The saved primary run contains no numeric market score.","high")]
    return record(s,"market_intelligence","completed" if score is not None else "partial",
      f"Reused primary market data. Status: {status}; signal score: {score if score is not None else 'not available'}; sources: {len(s.get('evidence',[]))}. No new trade values inferred.",
      {"status":status,"market_signal_score":score,"market_imports_usd":m.get("marketImportsUsd"),"year":m.get("latestAvailableYear"),"destination":s["case"].get("destination_country"),"hs_code":s["case"].get("hs_code")},todo)

def readiness(s):
    c=s["case"]; checks={"product":bool(c.get("product_name")),"destination":bool(c.get("destination_country")),
      "hs_code_user_supplied":bool(c.get("hs_code")),"specifications":bool(c.get("product_specifications")),
      "quantity":bool(c.get("quantity")),"incoterm":bool(c.get("incoterm")),"certifications":bool(c.get("certifications")),
      "packaging":bool(c.get("packaging"))}
    missing=[k for k,v in checks.items() if not v]
    todo=[task("readiness-"+k,"Complete exporter profile: "+k.replace("_"," "),"The field is absent from the shared case.","high" if k in {"product","destination","hs_code_user_supplied"} else "medium") for k in missing]
    pct=round((len(checks)-len(missing))*100/len(checks))
    return record(s,"export_readiness","completed" if not missing else "needs_input",f"Profile completeness is {pct}%; {len(missing)} fields require input. This is not certification or legal clearance.",{"checks":checks,"missing":missing,"completeness_pct":pct},todo)

def scout(s):
    raw=s["baseline"].get("opportunities") or []; found=[]
    for x in raw[:25]:
        if not isinstance(x,dict): continue
        u=x.get("sourceUrl") or x.get("url")
        name=str(x.get("organizationName") or x.get("name") or "").strip()
        try: p=urlparse(str(u))
        except Exception: continue
        if name and p.scheme in {"http","https"} and p.hostname and not p.username and not p.password:
            found.append({"organization":name[:220],"source_url":str(u)[:1000],"fit_status":str(x.get("fitStatus") or "prospect-only"),"buyer_signal":str(x.get("buyerSignal") or "Purchase intent not verified.")[:350]})
    todo=[] if found else [task("scout","Run dedicated public-source importer and supplier discovery","No source-linked counterparties were found in the primary run.")]
    return record(s,"buyer_supplier_scout","completed" if found else "needs_input",f"Carried forward {len(found)} source-linked prospects. A prospect is not a confirmed buyer.",{"candidates":found,"count":len(found)},todo)

def match(s):
    fit=s["baseline"].get("offerFit") or {}; opp=s["baseline"].get("opportunities") or []
    return record(s,"trade_matchmaker","completed" if fit or opp else "needs_input","Reused the baseline offer-fit result; this stage does not invent a match score or purchase intent.",{"primary_offer_fit":fit,"opportunity_count":len(opp),"profile_fields":{k:s["case"].get(k) for k in ("product_name","destination_country","hs_code","quantity","incoterm","certifications")}},[] if fit or opp else [task("match","Add comparable exporter and counterparty profiles","There is not enough structured data to compare fit.")])

def missions(s):
    dest=s["case"].get("destination_country")
    todo=[task("mission-calendar","Verify upcoming official trade fairs and missions"+(f" in {dest}" if dest else ""),"No official event calendar is attached to the baseline."),
          task("mission-channel","Identify relevant official export-promotion and chamber contacts","Confirm organizations and dates from primary sources before scheduling.")]
    return record(s,"market_entry_missions","needs_input","Prepared a bounded mission research plan. No event or meeting has been verified or booked.",{"destination":dest,"verified_events":[],"booking_executed":False},todo)

def compliance(s):
    official=[x for x in s.get("evidence",[]) if x.get("sourceClass") in {"official-primary","official-data"}]
    todo=[task("compliance-review","Have a qualified person verify current legal texts and product-specific applicability","This is not a legal opinion, tariff ruling or import clearance.","high")]
    if not official: todo.insert(0,task("compliance-sources","Collect current official customs, standards and product-safety sources","No evidence was classified as an official primary source.","high"))
    return record(s,"compliance_navigator","partial" if official else "needs_input",f"Found {len(official)} official-source records. Current legal status and applicability require human verification.",{"official_sources":official[:15],"legal_clearance_issued":False},todo)

def logistics(s):
    c=s["case"]; fields=("quantity","quantity_unit","incoterm","delivery_location")
    missing=[x for x in fields if not c.get(x)]
    todo=[]
    if missing: todo.append(task("logistics-inputs","Complete logistics inputs: "+", ".join(missing),"A landed-cost estimate requires complete shipment details."))
    todo.append(task("logistics-quotes","Obtain comparable written freight, insurance and handling quotes","No carrier rates or route matrix was supplied; no quote is estimated."))
    return record(s,"logistics_planner","needs_input","Prepared an input checklist only; no freight price, delivery time or route was invented.",{"inputs":{x:c.get(x) for x in fields},"missing":missing,"quotes":[],"route_optimized":False},todo)

def support(s):
    domains=("cepex.tn","cepex.nat.tn","commerce.gov.tn","tunisiaexport.tn","apii.tn")
    refs=[]
    for x in s.get("evidence",[]):
        host=(urlparse(x["url"]).hostname or "").lower()
        if any(host==d or host.endswith("."+d) for d in domains): refs.append(x)
    todo=[] if refs else [task("support-programmes","Check current CEPEX and Tunisian export-support programmes, eligibility and deadlines","No verified programme evidence is attached; no funding eligibility is claimed.")]
    return record(s,"export_support_guide","partial" if refs else "needs_input",f"Found {len(refs)} potential Tunisian export-support references. No grant or eligibility decision is claimed.",{"references":refs[:12],"eligibility_confirmed":False},todo)

def dealroom(s):
    todo=list(s.get("tasks",[])); c=s["case"]
    room={"case_id":c["case_id"],"tenant_id":c["tenant_id"],"title":str(c.get("product_name") or c["objective"])[:160],
          "destination":c.get("destination_country"),"stage_count":len(s.get("agent_stages",[])),"review_task_count":len(todo),
          "status":"pending_human_review","external_actions_executed":False}
    return record(s,"deal_room_coordinator","completed",f"Prepared a review packet with {len(todo)} human tasks across nine stages. No external action was executed.",{"review_room":room,"pending_tasks":todo})

g=StateGraph(State)
for n,f in [("market_intelligence",market),("export_readiness",readiness),("buyer_supplier_scout",scout),
 ("trade_matchmaker",match),("market_entry_missions",missions),("compliance_navigator",compliance),
 ("logistics_planner",logistics),("export_support_guide",support),("deal_room_coordinator",dealroom)]:
    g.add_node(n,f)
names=["market_intelligence","export_readiness","buyer_supplier_scout","trade_matchmaker","market_entry_missions","compliance_navigator","logistics_planner","export_support_guide","deal_room_coordinator"]
g.add_edge(START,names[0])
for a,b in zip(names,names[1:]): g.add_edge(a,b)
g.add_edge(names[-1],END)
graph=g.compile()

@app.get("/health")
async def health():
    return {"ok":True,"service":"tradebridge-shadow-agents","version":"0.2.0","agent_count":9,"stateless":True,"mode":"shadow"}

@app.get("/")
async def root():
    return await health()

@app.post("/api/shadow-runs")
async def shadow_run(request: Request):
    if not SECRET: raise HTTPException(503,"TRADEBRIDGE_SHARED_SECRET is not configured")
    raw=await request.body()
    if len(raw)>50000: raise HTTPException(413,"request too large")
    ts=request.headers.get("x-tradebridge-timestamp",""); sig=request.headers.get("x-tradebridge-signature","")
    if not ts.isdigit() or len(ts)!=10 or abs(time.time()-int(ts))>300: raise HTTPException(401,"invalid or expired timestamp")
    expected=hmac.new(SECRET.encode(),ts.encode()+b"."+raw,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,sig): raise HTTPException(401,"invalid signature")
    try: p=json.loads(raw)
    except Exception: raise HTTPException(400,"invalid JSON")
    if p.get("event")!="tradebridge.shadow.run": raise HTTPException(400,"unsupported event")
    case=p.get("case"); base=p.get("baseline"); baseline_id=str(p.get("baselineRunId") or "")
    if not isinstance(case,dict) or not isinstance(base,dict) or len(baseline_id)<8: raise HTTPException(422,"trusted baseline and case are required")
    try: uuid.UUID(str(case.get("case_id")))
    except Exception: raise HTTPException(422,"case_id must be a UUID")
    if len(str(case.get("tenant_id") or ""))<2 or len(str(case.get("objective") or ""))<12: raise HTTPException(422,"case fields are incomplete")
    if case.get("language","en") not in {"en","fr","ar"}: raise HTTPException(422,"unsupported language")
    if str(base.get("objective") or "").strip()!=str(case.get("objective") or "").strip() or str(base.get("language") or "en")!=case.get("language","en"):
        raise HTTPException(409,"baseline does not match shared case")
    hs=case.get("hs_code")
    if hs and (not str(hs).isdigit() or len(str(hs)) not in {2,4,6}): raise HTTPException(422,"HS code must be user supplied (2, 4 or 6 digits)")
    if case.get("incoterm") and case["incoterm"] not in TERMS: raise HTTPException(422,"unsupported Incoterm")
    started=time.perf_counter()
    state={"case":case,"baseline":base,"evidence":sources(base),"agent_stages":[],"artifacts":{},"tasks":[],"trace":[]}
    out=graph.invoke(state); stages=out.get("agent_stages",[])
    return {"ok":True,"mode":"shadow","authoritative":False,"baseline_run_id":baseline_id,"case_id":case["case_id"],
      "agent_count":len(stages),"completed_agent_count":sum(1 for x in stages if x["status"] in {"completed","partial","needs_input"}),
      "agent_stages":stages,"artifacts":out.get("artifacts",{}),"evidence":out.get("evidence",[]),"tasks":out.get("tasks",[]),
      "trace":out.get("trace",[]),"duration_ms":round((time.perf_counter()-started)*1000),
      "manual_review_required":True,"external_actions_executed":False,"notes":[
      "Nine deterministic LangGraph workflow agents; no independent model calls in this initial release.",
      "Outputs are derived only from the trusted primary run and the structured case.",
      "No new facts, active buyer claims, legal decisions, freight quotes or external actions are generated.",
      "The primary TradeBridge research result remains authoritative."]}
