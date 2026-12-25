#!/usr/bin/env python3
"""AXIOM weekly rankings. Standard library only; no network or git writes."""
import argparse
import json
import math
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

VERSION = '1.1.0'
WEIGHTS = dict(rev_growth=.25, eps_growth=.25, fcf_margin=.20,
               net_margin=.10, rev_accel=.10, eps_accel=.10)
SPECIAL = {'financial_institution', 'investment_vehicle', 'real_estate', 'financial', 'investment'}

def num(x):
    if isinstance(x, dict):
        x = x.get('value') if x.get('status') == 'ready' else None
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None

def dates(x):
    return {m.group(1) for s in (x or {}).get('source_record_ids', [])
            if (m := re.search(r':(\d{4}-\d{2}-\d{2}):FY$', str(s)))} if isinstance(x, dict) else set()

def growth(a,b,minimum):
    return (b/a-1)*100 if a is not None and b is not None and a >= minimum and b > 0 else None

def percentile(values):
    ordered = sorted(values); n = len(ordered); result = {}; i = 0
    while i < n:
        j = i+1
        while j < n and ordered[j] == ordered[i]: j += 1
        result[ordered[i]] = 100*(i+j-1)/2/(n-1) if n>1 else 50
        i=j
    return result

def extract(d, fallback, year):
    c=d.get('company') or {}; s=d.get('primary_security') or {}; f=d.get('financials') or {}
    h=d.get('valuation_horizons') or {}; cy=h.get('CURRENT_FY') or {}; ny=h.get('NEXT_FY') or {}
    ticker=s.get('ticker'); cid=c.get('company_id') or fallback
    if not ticker: return None
    a,b=num(cy.get('fiscal_year')),num(ny.get('fiscal_year'))
    valid=a in (year,year+1) and b==a+1
    r0,r1,r2=num(f.get('revenue')),num(cy.get('revenue')),num(ny.get('revenue'))
    e0,e1,e2=num(f.get('trailing_eps')),num(cy.get('eps')),num(ny.get('eps'))
    net,ocf,capex,fcf=[num(f.get(k)) for k in ('net_income','operating_cash_flow','capital_expenditures','free_cash_flow')]
    rd=dates(f.get('revenue')); usd=(f.get('revenue') or {}).get('currency')=='USD' if isinstance(f.get('revenue'),dict) else False
    archetype=((d.get('valuation') or {}).get('routing') or {}).get('archetype')
    def matched(keys):
        return len(rd)==1 and all(dates(f.get(k))==rd and f[k].get('currency') in ('USD',None) for k in keys)
    rg1=growth(r0,r1,1e8) if valid and usd else None
    rg2=growth(r1,r2,1e8) if valid and usd else None
    eg1=growth(e0,e1,.10) if valid else None
    eg2=growth(e1,e2,.10) if valid else None
    nm=net/r0*100 if usd and r0 is not None and r0>=1e8 and net is not None and matched(['net_income']) else None
    fm=fcf/r0*100 if usd and r0 is not None and r0>=1e8 and None not in (fcf,ocf,capex) and matched(['operating_cash_flow','capital_expenditures','free_cash_flow']) and math.isclose(ocf-abs(capex),fcf,rel_tol=.001,abs_tol=1) and archetype not in SPECIAL else None
    if nm is not None and abs(nm)>100: nm=None
    if fm is not None and abs(fm)>100: fm=None
    row=dict(company_id=cid,ticker=ticker,company_name=c.get('display_name') or ticker, fiscal_year_current=a,fiscal_year_next=b,financial_date=next(iter(rd)) if len(rd)==1 else None,archetype=archetype,rev_growth_current=rg1,rev_growth=rg2,eps_growth_current=eg1,eps_growth=eg2,rev_accel=rg2-rg1 if None not in (rg1,rg2) else None,eps_accel=eg2-eg1 if None not in (eg1,eg2) else None,net_margin=nm,fcf_margin=fm, revenue_current=r1,revenue_next=r2,eps_current=e1,eps_next=e2,financial_basis='annual_reported',acceleration_basis='reported_baseline_unverified')
    reasons=[]
    if any(row[k] is None for k in WEIGHTS): reasons.append('missing_or_invalid_metric')
    if archetype in SPECIAL: reasons.append('special_financial_structure')
    if any(v is None or v<=0 for v in (net,ocf,fcf,rg2,eg2)): reasons.append('non_positive_profit_cashflow_or_forward_growth')
    row['composite_exclusion_reasons']=reasons
    return row

def atomic(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n',encoding='utf-8'); tmp.replace(path)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--root',type=Path,default=Path('data/generated/full_market_coverage/per-company')); p.add_argument('--output',type=Path,required=True); p.add_argument('--as-of',type=date.fromisoformat,default=datetime.now(timezone(timedelta(hours=8))).date()); p.add_argument('--min-files',type=int,default=5000); args=p.parse_args()
    root=args.root.resolve(); out=args.output.resolve()
    if any((q/'.git').exists() for q in (out,*out.parents)): p.error('Output must be outside a Git repository')
    files=sorted(root.glob('*.json'))
    if len(files)<args.min_files: raise SystemExit('Insufficient input files; no publication')
    rows=[]; seen=set(); errors=Counter()
    for path in files:
        try: row=extract(json.loads(path.read_text()),path.stem,args.as_of.year)
        except (ValueError,TypeError,AttributeError,KeyError,OverflowError) as exc:
            errors[type(exc).__name__]+=1; continue
        if row is None or row['company_id'] in seen: errors['missing_or_duplicate']+=1; continue
        seen.add(row['company_id']); rows.append(row)
    if sum(errors.values())>len(files)*.01: raise SystemExit(f'Too many input errors: {errors}')
    eligible=[r for r in rows if not r['composite_exclusion_reasons']]
    if not eligible: raise SystemExit('No composite candidates')
    for k,w in WEIGHTS.items():
        lookup=percentile([r[k] for r in eligible])
        for r in eligible: r['score']=r.get('score',0)+lookup[r[k]]*w
    week=args.as_of-timedelta(days=(args.as_of.weekday()+1)%7); key=week.isoformat()
    history=out/'history'; prior=history/f'{(week-timedelta(days=7)).isoformat()}.json'
    previous=json.loads(prior.read_text()) if prior.exists() else None
    if previous and previous.get('version')!=VERSION: previous=None
    rankings={}; full={}
    for ranking_key in ('score',*WEIGHTS,*(f'quality_{k}' for k in WEIGHTS)):
        metric=ranking_key.removeprefix('quality_')
        pool=eligible if ranking_key=='score' or ranking_key.startswith('quality_') else [r for r in rows if r[metric] is not None]
        ordered=sorted(pool,key=lambda r:(-r[metric],r['ticker'],r['company_id']))
        if not ordered: raise SystemExit(f'Empty ranking: {metric}')
        old=(previous or {}).get('ranks',{}).get(ranking_key,{})
        full[ranking_key]={r['company_id']:i for i,r in enumerate(ordered,1)}
        top=[]
        for i,r in enumerate(ordered[:100],1):
            before=old.get(r['company_id']); item=dict(r,rank=i,previous_rank=before,rank_change=before-i if before is not None else None,rank_status='baseline' if previous is None else ('newly_eligible' if before is None else ('entered_top100' if before>100 else 'continuing')))
            top.append(item)
        rankings[ranking_key]={'eligible_count':len(ordered),'rows':top}
        print(f'\n{ranking_key}: {len(ordered)} eligible')
        for r in top[:10]: print(f"{r['rank']:3} {r['ticker']:8} {r[metric]:10.2f}")
    payload=dict(version=VERSION,week=key,as_of=args.as_of.isoformat(),generated_at=datetime.now(timezone.utc).isoformat(),files_scanned=len(files),companies=len(rows),composite_eligible=len(eligible),weights=WEIGHTS,previous_week=previous.get('week') if previous else None,rankings=rankings,errors=dict(errors),warnings=['Annual cash flow, not TTM','Historical EPS period and estimate currency not independently verified','Acceleration baseline not verified as consecutive fiscal years','Composite eligibility differs from V0.1 due to independent metric validation and archetype handling'])
    atomic(history/f'{key}.json',dict(version=VERSION,week=key,ranks=full))
    atomic(out/'latest.json',payload)
    atomic(out/'diagnostics.json',{'companies':[{'ticker':r['ticker'],'company_id':r['company_id'],'composite_exclusion_reasons':r['composite_exclusion_reasons'],'available_metrics':[k for k in WEIGHTS if r[k] is not None]} for r in rows]})
    print(f'\nScanned {len(files)}; composite {len(eligible)}; output {out}')

if __name__=='__main__': main()
