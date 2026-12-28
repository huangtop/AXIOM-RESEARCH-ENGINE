#!/usr/bin/env python3
"""AXIOM weekly rankings. Standard library only; no network or git writes."""
import argparse
import json
import math
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

VERSION = '1.4.1'
PRICE_METRICS = ('price_5d', 'price_20d', 'price_60d')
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

def extract(d, fallback, as_of):
    """Validate rankings against reported fiscal periods, not calendar rollover."""
    c = d.get('company') or {}
    s = d.get('primary_security') or {}
    f = d.get('financials') or {}
    h = d.get('valuation_horizons') or {}
    cy, ny = h.get('CURRENT_FY') or {}, h.get('NEXT_FY') or {}

    ticker = s.get('ticker')
    if not ticker:
        return None

    cid = c.get('company_id') or fallback
    a, b = num(cy.get('fiscal_year')), num(ny.get('fiscal_year'))
    years_valid = (
        a is not None and b is not None
        and a.is_integer() and b.is_integer()
        and b == a + 1
    )

    rf = f.get('revenue') or {}
    actual_fy = num(rf.get('fiscal_year'))
    if actual_fy is not None and not actual_fy.is_integer():
        actual_fy = None

    rd = dates(rf)
    report_end = next(iter(rd)) if len(rd) == 1 else None
    report_date = dt(report_end) if report_end else None
    age = (as_of - report_date).days if report_date else None

    start_date = dt(rf.get('period_start'))
    period_valid = (
        report_date is not None
        and rf.get('period_end') in (None, report_end)
        and (
            start_date is None
            or 300 <= (report_date - start_date).days <= 430
        )
    )
    fresh = age is not None and 0 <= age <= 550
    usd = rf.get('currency') == 'USD'

    if not years_valid:
        status = 'invalid_estimate_years'
    elif actual_fy is None:
        status = 'missing_actual_fiscal_year'
    elif a == actual_fy:
        status = 'same_year_overlap'
    elif a < actual_fy:
        status = 'estimate_behind_actual'
    elif a > actual_fy + 1:
        status = 'fiscal_year_gap'
    elif not period_valid or not usd:
        status = 'unverified_annual_report_basis'
    elif not fresh:
        status = 'stale_or_future_reported_annual'
    else:
        status = 'consecutive_fiscal_years'

    r0, r1, r2 = (
        num(f.get('revenue')),
        num(cy.get('revenue')),
        num(ny.get('revenue')),
    )
    e0, e1, e2 = (
        num(f.get('trailing_eps')),
        num(cy.get('eps')),
        num(ny.get('eps')),
    )
    net, ocf, capex, fcf = [
        num(f.get(k)) for k in (
            'net_income',
            'operating_cash_flow',
            'capital_expenditures',
            'free_cash_flow',
        )
    ]

    revenue_valid = (
        status == 'consecutive_fiscal_years'
        and r0 is not None
    )
    eps_valid = (
        revenue_valid
        and e0 is not None
        and all(
            dates(f.get(k)) == rd
            for k in (
                'trailing_eps',
                'net_income',
                'diluted_shares_outstanding',
            )
        )
        and all(
            num((f.get(k) or {}).get('fiscal_year'))
            in (None, actual_fy)
            for k in (
                'net_income',
                'diluted_shares_outstanding',
            )
        )
    )

    rg1 = growth(r0, r1, 1e8) if revenue_valid else None
    rg2 = growth(r1, r2, 1e8) if years_valid else None
    eg1 = growth(e0, e1, .10) if eps_valid else None
    eg2 = growth(e1, e2, .10) if years_valid else None

    archetype = (
        ((d.get('valuation') or {}).get('routing') or {})
        .get('archetype')
    )

    def matched(keys):
        return len(rd) == 1 and all(
            dates(f.get(k)) == rd
            and (f.get(k) or {}).get('currency') in ('USD', None)
            for k in keys
        )

    nm = (
        net / r0 * 100
        if revenue_valid and r0 >= 1e8
        and net is not None and matched(['net_income'])
        else None
    )
    fm = (
        fcf / r0 * 100
        if revenue_valid and r0 >= 1e8
        and None not in (fcf, ocf, capex)
        and matched([
            'operating_cash_flow',
            'capital_expenditures',
            'free_cash_flow',
        ])
        and math.isclose(
            ocf - abs(capex), fcf,
            rel_tol=.001, abs_tol=1
        )
        and archetype not in SPECIAL
        else None
    )

    if nm is not None and abs(nm) > 100:
        nm = None
    if fm is not None and abs(fm) > 100:
        fm = None

    ra = (
        rg2 - rg1
        if rg1 is not None and rg2 is not None
        else None
    )
    ea = (
        eg2 - eg1
        if eg1 is not None and eg2 is not None
        else None
    )

    row = dict(
        company_id=cid,
        ticker=ticker,
        company_name=c.get('display_name') or ticker,
        fiscal_year_current=a,
        fiscal_year_next=b,
        actual_fiscal_year=actual_fy,
        fiscal_validation_status=status,
        revenue_baseline_valid=revenue_valid,
        eps_baseline_valid=eps_valid,
        reported_annual_age_days=age,
        financial_date=report_end,
        archetype=archetype,
        rev_growth_current=rg1,
        rev_growth=rg2,
        eps_growth_current=eg1,
        eps_growth=eg2,
        rev_accel=ra,
        eps_accel=ea,
        net_margin=nm,
        fcf_margin=fm,
        revenue_current=r1,
        revenue_next=r2,
        eps_current=e1,
        eps_next=e2,
        financial_basis='annual_reported',
        acceleration_basis=(
            'verified_consecutive_reported_fiscal_years'
            if ra is not None and ea is not None
            else 'unavailable_unverified_baseline'
        ),
    )

    reasons = []
    if any(row[k] is None for k in WEIGHTS):
        reasons.append('missing_or_invalid_metric')
    if archetype in SPECIAL:
        reasons.append('special_financial_structure')
    if any(
        v is None or v <= 0
        for v in (net, ocf, fcf, rg2, eg2)
    ):
        reasons.append(
            'non_positive_profit_cashflow_or_forward_growth'
        )
    if status != 'consecutive_fiscal_years':
        reasons.append(status)
    elif not eps_valid:
        reasons.append('eps_baseline_unverified')

    row['composite_exclusion_reasons'] = reasons
    return row


def add_price_momentum(rows, root, as_of):
    # Conservative raw-close returns: quarantine inconsistent price transitions.
    sessions=[]; skipped=[]; counts=Counter()
    for path in sorted(root.glob('*.json'), reverse=True):
        try: day=date.fromisoformat(path.stem)
        except ValueError: continue
        if day>as_of: continue
        d=json.loads(path.read_text()); snap=d.get('symbols')
        if d.get('session_date')!=day.isoformat() or not isinstance(snap,dict):
            raise SystemExit(f'Invalid price snapshot: {path}')
        if day.weekday()>=5 or (day.month==11 and day.weekday()==3 and 22<=day.day<=28):
            skipped.append(day.isoformat()); continue
        if len(snap)<1000:
            # Do not silently bridge a potentially missing real trading day.
            counts['low_coverage_session']+=1
            break
        sessions.append((day,snap))
        if len(sessions)==61: break
    sessions.reverse()
    stale=not sessions or (as_of-sessions[-1][0]).days>7
    for row in rows:
        ticker=row['ticker']; prices=[]; changes=[]; bad=[]
        for day,snap in sessions:
            item=snap.get(ticker) or {}; close=num(item.get('close'))
            prices.append(close if close is not None and close>0 and item.get('currency')=='USD' and item.get('session_date')==day.isoformat() else None)
            changes.append(num(item.get('change_pct')))
        for i in range(1,len(prices)):
            a,b=prices[i-1:i+1]; reported=changes[i]
            if a is None or b is None: reason='missing_close'
            else:
                raw=(b/a-1)*100
                if reported is not None and abs(raw-reported)>max(.15,abs(reported)*.005): reason='price_change_mismatch'
                elif raw>=100 or raw<=-50: reason='large_jump_quarantine'
                else: reason=None
            bad.append(reason)
        row['price_date']=sessions[-1][0].isoformat() if sessions else None
        for n in (5,20,60):
            reason='stale_or_insufficient_history' if stale or len(prices)<=n else next((x for x in bad[-n:] if x),None)
            row[f'price_{n}d']=None if reason else growth(prices[-n-1],prices[-1],1e-12)
            if reason: counts[f'{n}d:{reason}']+=1
    return {'latest_session':sessions[-1][0].isoformat() if sessions else None,'basis':'screened_unadjusted_cached_close','start_sessions':{str(n):sessions[-n-1][0].isoformat() if len(sessions)>n else None for n in (5,20,60)},'skipped_non_sessions':skipped,'exclusions':dict(counts)}

QUARTER_WEIGHTS = {'quarter_score': {'rev_qoq':.20,'rev_yoy':.20,'eps_qoq':.15,'eps_yoy':.15,'quarter_net_margin':.30}, 'quarter_qoq_score': {'rev_qoq':.35,'eps_qoq':.40,'quarter_net_margin':.25}, 'quarter_yoy_score': {'rev_yoy':.40,'eps_yoy':.30,'quarter_net_margin':.30}}
QUARTER_METRICS = ('rev_qoq','rev_yoy','eps_qoq','eps_yoy','quarter_net_margin','quarter_fcf_margin','quarter_turnaround')

def dt(v):
    try: return date.fromisoformat(str(v))
    except (ValueError,TypeError): return None

def fiscal_index(p):
    try:
        return int(p['fiscal_year'])*4+int(p['fiscal_period'][1]) if p['fiscal_period'] in ('Q1','Q2','Q3','Q4') else None
    except (ValueError,TypeError,KeyError): return None

def quarter_value(p,k):
    if not p: return None
    m=(p.get('metrics') or {}).get(k) or {}
    a,b=dt(m.get('period_start')),dt(m.get('period_end'))
    if m.get('currency')!='USD' or not a or not b or b!=dt(p.get('period_end')) or not 70<=(b-a).days+1<=110: return None
    return num(m)

def aligned(p,keys):
    return all(quarter_value(p,k) is not None for k in keys) and len({(p['metrics'][k]['period_start'],p['metrics'][k]['period_end']) for k in keys})==1

def add_quarter(row,d,as_of):
    row.update({k:None for k in (*QUARTER_METRICS,*QUARTER_WEIGHTS)})
    row['quarter_status']='insufficient_quarter_data'
    row['quarter_latest']=None
    periods={}
    for p in (d.get('financial_history') or {}).get('periods') or []:
        end,filed=dt(p.get('period_end')),dt(p.get('filed_at'))
        if fiscal_index(p) is None or not end or not filed or not end<=filed<=as_of: continue
        if end not in periods or p['filed_at']>periods[end]['filed_at']: periods[end]=p
    ordered=sorted(periods.items())
    if not ordered: return
    end,q=ordered[-1]; idx=fiscal_index(q)
    row['quarter_latest']=str(end)
    if (as_of-end).days>150:
        row['quarter_status']='stale_quarter'; return
    row['quarter_status']='fresh_latest_quarter'
    prev=None
    if len(ordered)>=2:
        e,p=ordered[-2]
        if idx-fiscal_index(p)==1 and 70<=(end-e).days<=110: prev=p
    ys=[p for e,p in ordered[:-1] if fiscal_index(p)==idx-4 and 340<=(end-e).days<=390]
    yr=ys[0] if len(ys)==1 else None
    row.update(quarter_previous=prev['period_end'] if prev else None,quarter_year_ago=yr['period_end'] if yr else None,quarter_filed_at=q['filed_at'])
    r=quarter_value(q,'revenue'); ep=quarter_value(q,'diluted_eps')
    row.update(quarter_revenue=r,quarter_eps=ep)
    for suffix,p in [('qoq',prev),('yoy',yr)]:
        a=quarter_value(p,'revenue'); b=quarter_value(p,'diluted_eps')
        row['quarter_revenue_'+suffix+'_base']=a; row['quarter_eps_'+suffix+'_base']=b
        row['rev_'+suffix]=growth(a,r,1e8) if r is not None and r>=1e8 else None
        row['eps_'+suffix]=growth(b,ep,.10)
    if r is not None and r>=1e8:
        if aligned(q,['revenue','net_income']):
            v=quarter_value(q,'net_income')/r*100
            if abs(v)<=100: row['quarter_net_margin']=v
        if row['archetype'] not in SPECIAL and aligned(q,['revenue','operating_cash_flow','capital_expenditures']):
            v=(quarter_value(q,'operating_cash_flow')-abs(quarter_value(q,'capital_expenditures')))/r*100
            if abs(v)<=100: row['quarter_fcf_margin']=v
    old=row['quarter_eps_qoq_base']; rg=row['rev_qoq']
    if old is not None and old<=0 and ep is not None and ep>0 and rg is not None and rg>0: row['quarter_turnaround']=rg

def score_quarters(rows):
    for mode,weights in QUARTER_WEIGHTS.items():
        pool=[r for r in rows if r['archetype'] not in SPECIAL and all(r[k] is not None and r[k]>0 for k in weights)]
        for r in pool: r[mode]=0.
        for k,w in weights.items():
            lookup=percentile([r[k] for r in pool])
            for r in pool: r[mode]+=lookup[r[k]]*w


def atomic(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n',encoding='utf-8'); tmp.replace(path)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--root',type=Path,default=Path('data/generated/full_market_coverage/per-company')); p.add_argument('--output',type=Path,required=True); p.add_argument('--as-of',type=date.fromisoformat,default=datetime.now(timezone(timedelta(hours=8))).date()); p.add_argument('--min-files',type=int,default=5000); p.add_argument('--price-root',type=Path,default=Path('data/generated/provider_cache/yahoo/daily_close')); args=p.parse_args()
    root=args.root.resolve(); out=args.output.resolve()
    if any((q/'.git').exists() for q in (out,*out.parents)): p.error('Output must be outside a Git repository')
    files=sorted(root.glob('*.json'))
    if len(files)<args.min_files: raise SystemExit('Insufficient input files; no publication')
    rows=[]; seen=set(); errors=Counter()
    for path in files:
        try:
            d=json.loads(path.read_text()); row=extract(d,path.stem,args.as_of)
            if row is not None: add_quarter(row,d,args.as_of)
        except (ValueError,TypeError,AttributeError,KeyError,OverflowError) as exc:
            errors[type(exc).__name__]+=1; continue
        if row is None or row['company_id'] in seen: errors['missing_or_duplicate']+=1; continue
        seen.add(row['company_id']); rows.append(row)
    if sum(errors.values())>len(files)*.01: raise SystemExit(f'Too many input errors: {errors}')
    score_quarters(rows)
    price_basis=add_price_momentum(rows,args.price_root,args.as_of)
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
    for ranking_key in ('score',*WEIGHTS,*(f'quality_{k}' for k in WEIGHTS),*PRICE_METRICS,*QUARTER_WEIGHTS,*QUARTER_METRICS):
        metric=ranking_key.removeprefix('quality_')
        pool=eligible if ranking_key=='score' or ranking_key.startswith('quality_') else [r for r in rows if r[metric] is not None]
        ordered=sorted(pool,key=lambda r:(-r[metric],r['ticker'],r['company_id']))
        if not ordered and metric not in (*PRICE_METRICS,*QUARTER_WEIGHTS,*QUARTER_METRICS): raise SystemExit(f'Empty ranking: {metric}')
        old=(previous or {}).get('ranks',{}).get(ranking_key,{})
        full[ranking_key]={r['company_id']:i for i,r in enumerate(ordered,1)}
        top=[]
        for i,r in enumerate(ordered[:100],1):
            before=old.get(r['company_id']); item=dict(r,rank=i,previous_rank=before,rank_change=before-i if before is not None else None,rank_status='baseline' if previous is None else ('newly_eligible' if before is None else ('entered_top100' if before>100 else 'continuing')))
            top.append(item)
        rankings[ranking_key]={'eligible_count':len(ordered),'rows':top}
        print(f'\n{ranking_key}: {len(ordered)} eligible')
        for r in top[:10]: print(f"{r['rank']:3} {r['ticker']:8} {r[metric]:10.2f}")
    payload=dict(version=VERSION,week=key,as_of=args.as_of.isoformat(),generated_at=datetime.now(timezone.utc).isoformat(),files_scanned=len(files),companies=len(rows),composite_eligible=len(eligible),weights=WEIGHTS,quarter_weights=QUARTER_WEIGHTS,quarter_coverage=dict(Counter(r["quarter_status"] for r in rows)),price_basis=price_basis,previous_week=previous.get('week') if previous else None,rankings=rankings,errors=dict(errors),warnings=['Price momentum uses screened unadjusted cached closes; unverified corporate actions and missing market sessions may still distort returns; not total return','Forward revenue estimate currency not independently verified','Annual cash flow, not TTM','Historical EPS period and estimate currency not independently verified','Acceleration requires consecutive fiscal years; estimate currency and EPS accounting basis remain unverified','Composite eligibility differs from V0.1 due to independent metric validation and archetype handling'])
    atomic(history/f'{key}.json',dict(version=VERSION,week=key,ranks=full))
    atomic(out/'latest.json',payload)
    atomic(out/'diagnostics.json',{'companies':[{'ticker':r['ticker'],'company_id':r['company_id'],'composite_exclusion_reasons':r['composite_exclusion_reasons'],'quarter_status':r['quarter_status'],
        'actual_fiscal_year':r['actual_fiscal_year'],
        'fiscal_validation_status':r['fiscal_validation_status'],
        'revenue_baseline_valid':r['revenue_baseline_valid'],
        'eps_baseline_valid':r['eps_baseline_valid'],
        'available_metrics':[k for k in (*WEIGHTS,*PRICE_METRICS,*QUARTER_WEIGHTS,*QUARTER_METRICS) if r[k] is not None]} for r in rows]})
    print(f'\nScanned {len(files)}; composite {len(eligible)}; output {out}')

if __name__=='__main__': main()
