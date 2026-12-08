"""Cross-day close allocation review from original fills and exact native lots.

This pure planner grants no send permission. Pending/UNKNOWN quantities remain
reserved by offset until matching terminal/detail evidence proves otherwise.
"""
from online_trader.contracts.codec import content_hash
from online_trader.domain.values import quantity
from online_trader.errors import TraderError
from online_trader.scheduling.calendar import _day


def replay_lots(contract_id,direction,current_day,fills,*,require_allocations,historical_first_on_combined=False):
    _day(current_day);lots=[];seen=set()
    if direction not in {'LONG','SHORT'}:raise TraderError('E_SCOPE','Expected an explicit owned side')
    if type(fills) is not list:raise TraderError('E_FACT_BARRIER','Explicit original position facts are required')
    separated=contract_id.split('.')[0] in {'SHFE','INE'}
    for fill in sorted(fills,key=lambda row:int(row['event_seq'])):
        if (fill['contract_id']!=contract_id or fill['direction']!=direction or fill['trade_key'] in seen):
            raise TraderError('E_OWNERSHIP','Fill scope or original identity differs')
        seen.add(fill['trade_key']);day=_day(fill['trading_day']);qty=quantity(fill['quantity'],positive=True)
        if day>current_day:raise TraderError('E_FACT_BARRIER','A fill belongs to a future cabinet day')
        owner=fill.get('position_cycle_id')
        if require_allocations and not isinstance(owner,str):
            raise TraderError('E_OWNERSHIP','Every original fill needs its cycle allocation')
        if fill['effect'] in {'OPEN','ADOPTED_TODAY','ADOPTED_HISTORICAL'}:
            lots.append({'day':day,'quantity':qty,'owner':owner,'lot_key':fill['trade_key'],
                'already_historical':fill['effect']=='ADOPTED_HISTORICAL'})
        elif fill['effect']=='EXTERNAL_REDUCE':
            remaining=qty;bucket=fill['bucket']
            if bucket not in {'today','historical'}:raise TraderError('E_FACT_BARRIER','External reduction bucket is invalid')
            for lot in lots:
                is_today=lot['day']==day and not lot['already_historical']
                if (lot['owner']==owner and lot['day']<=day and is_today==(bucket=='today')
                        and ('lot_key' not in fill or fill['lot_key']==lot['lot_key'])):
                    matched=min(remaining,lot['quantity']);remaining-=matched;lot['quantity']-=matched
            if remaining:raise TraderError('E_OWNERSHIP','Reviewed reduction exceeds its original cycle bucket')
        elif fill['effect']=='REDUCE':
            offset=fill.get('offset_kind')
            if separated and offset not in {'CLOSE_TODAY','CLOSE_YESTERDAY','CLOSETODAY','CLOSE'}:
                raise TraderError('E_FACT_BARRIER','Original reduction lacks its native offset')
            if not separated and offset!='CLOSE':
                raise TraderError('E_FACT_BARRIER','A combined-exchange close needs its original CLOSE offset')
            remaining=qty
            # Combined exchanges (DCE/CZCE/CFFEX/GFEX) and TqSdk trade_future.py
            # deduct historical lots first on CLOSE; legacy multi-cycle fixtures
            # also test today-first ordering.
            if separated:
                candidates=lots
            elif historical_first_on_combined:
                candidates=sorted(lots,key=lambda lot:not (lot['day']!=day or lot['already_historical']))
            else:
                candidates=sorted(lots,key=lambda lot:lot['day']!=day or lot['already_historical'])
            for lot in candidates:
                eligible=(not require_allocations or lot['owner']==owner) and lot['day']<=day
                is_today=lot['day']==day and not lot['already_historical']
                eligible=eligible and (not separated or is_today==(offset in {'CLOSE_TODAY','CLOSETODAY'}))
                if eligible:
                    matched=min(remaining,lot['quantity']);remaining-=matched;lot['quantity']-=matched
            if remaining:raise TraderError('E_OWNERSHIP','Confirmed closes exceed the proved original lot bucket')
        else:raise TraderError('E_FACT_BARRIER','Unknown fill effect')
    return lots


def close_routes(*,contract_id,direction,current_day,fills,native,orders,target_quantity,position_cycle_id=None,allow_external=False,historical_first_on_combined=False):
    """Allocate the remaining exit across proved lots and existing reservations."""
    quantity(target_quantity)
    separated=contract_id.split('.')[0] in {'SHFE','INE'}
    if type(orders) is not list:raise TraderError('E_FACT_BARRIER','Explicit original order facts are required')
    effective_historical_first=bool(historical_first_on_combined)
    lots=replay_lots(contract_id,direction,current_day,fills,require_allocations=position_cycle_id is not None,
                     historical_first_on_combined=effective_historical_first)
    today=sum(l['quantity'] for l in lots if l['day']==current_day and not l['already_historical'])
    historical=sum(l['quantity'] for l in lots)-today
    if (type(native) is not dict or set(native)!={'today','historical','total'} or
            any(type(v) is not int or v<0 for v in native.values()) or
            native['today']+native['historical']!=native['total']):
        raise TraderError('E_OWNERSHIP','Native today/historical quantities do not exactly match original owned fills')
    if not separated and native!={'today':today,'historical':historical,'total':today+historical}:
        alt_historical_first=not effective_historical_first
        alt_lots=replay_lots(contract_id,direction,current_day,fills,
                             require_allocations=position_cycle_id is not None,
                             historical_first_on_combined=alt_historical_first)
        alt_today=sum(l['quantity'] for l in alt_lots if l['day']==current_day and not l['already_historical'])
        alt_historical=sum(l['quantity'] for l in alt_lots)-alt_today
        if (native=={'today':alt_today,'historical':alt_historical,'total':alt_today+alt_historical}
                or (allow_external and native['today']>=alt_today and native['historical']>=alt_historical
                    and not (native['today']>=today and native['historical']>=historical))):
            lots,today,historical=alt_lots,alt_today,alt_historical
            effective_historical_first=alt_historical_first
    if allow_external:
        if separated and (native['today']<today or native['historical']<historical):
            raise TraderError('E_OWNERSHIP','Native split buckets cannot cover original owned fills')
        if not separated and native['total']<today+historical:
            raise TraderError('E_OWNERSHIP','Native total quantity cannot cover original owned fills')
    elif native!={'today':today,'historical':historical,'total':today+historical}:
        raise TraderError('E_OWNERSHIP','Native today/historical quantities do not exactly match original owned fills')
    selected=[l for l in lots if position_cycle_id is None or l['owner']==position_cycle_id]
    selected_today=sum(l['quantity'] for l in selected if l['day']==current_day and not l['already_historical'])
    selected_lots={'today':selected_today,'historical':sum(l['quantity'] for l in selected)-selected_today}
    if target_quantity>sum(selected_lots.values()):raise TraderError('E_RISK','Requested reduction exceeds the exact owned cycle quantity')
    reserved={'today':0,'historical':0,'combined':0}
    selected_reserved={'today':0,'historical':0,'combined':0}
    for order in orders:
        if order['contract_id']!=contract_id or order['direction']!=direction:raise TraderError('E_OWNERSHIP','Pending close belongs to another side')
        original=quantity(order['original_qty'],positive=True);filled=quantity(order['filled_qty'])
        if filled>original:raise TraderError('E_FACT_BARRIER','Order fill exceeds original quantity')
        terminal=order.get('terminal_confirmed') is True and order.get('reported_fill_qty')==filled and order.get('send_state') not in {'UNKNOWN','SEND_POSSIBLE'}
        remaining=0 if terminal or order.get('send_state')=='DEFINITELY_NOT_SENT' and filled==0 else original-filled
        if not remaining:continue
        if order.get('trading_day')!=current_day:
            raise TraderError('E_FACT_BARRIER','A pending close from another or unknown cabinet day needs native terminal reconciliation')
        offset=order.get('native_offset')
        bucket='combined' if not separated else 'today' if offset=='CLOSETODAY' else 'historical' if offset=='CLOSE' else None
        if bucket is None:raise TraderError('E_FACT_BARRIER','Pending close offset is unproved')
        reserved[bucket]+=remaining
        if position_cycle_id is not None and not isinstance(order.get('position_cycle_id'),str):
            raise TraderError('E_OWNERSHIP','Pending closes need their original cycle allocation')
        if position_cycle_id is None or order['position_cycle_id']==position_cycle_id:
            selected_reserved[bucket]+=remaining
    available={'today':today-reserved['today'],'historical':historical-reserved['historical']}
    if min(available.values())<0 or reserved['combined']>today+historical:raise TraderError('E_FACT_BARRIER','Close reservations exceed the proved native bucket')
    selected_available={key:selected_lots[key]-selected_reserved[key] for key in selected_lots}
    if min(selected_available.values())<0 or selected_reserved['combined']>sum(selected_lots.values()):
        raise TraderError('E_FACT_BARRIER','Close reservations exceed their own cycle bucket')
    uncovered=max(0,target_quantity-sum(selected_reserved.values()))
    desired=min(uncovered,
                max(0,today+historical-sum(reserved.values())))
    reasons=[]
    if target_quantity and not uncovered:reasons.append('TARGET_COVERED_BY_PENDING')
    if not separated:
        if effective_historical_first:
            if selected_lots['historical']<historical:
                # Under historical-first combined CLOSE (DCE/CZCE/CFFEX/GFEX and
                # TqSdk trade_future.py), CLOSE deducts historical lots before
                # today's lots and cannot spend another cycle's historical lots.
                safe=max(0,selected_lots['historical']-selected_reserved['combined'])
                if desired>safe:reasons.append('COMBINED_CLOSE_WOULD_SPEND_OTHER_CYCLE_HISTORICAL')
                desired=min(desired,safe)
        elif selected_lots['today']<today:
            # CLOSE cannot select historical lots while another cycle still owns
            # today's lots. Pending orders are not proof those lots have closed.
            safe=max(0,selected_lots['today']-selected_reserved['combined'])
            if desired>safe:reasons.append('COMBINED_CLOSE_WOULD_SPEND_OTHER_CYCLE_TODAY')
            desired=min(desired,safe)
    routes=[]
    if separated:
        # DSV does not override the pinned SDK's "今昨,开" offset priority.
        # Native execution order is separate from FIFO monetary cost.
        for bucket,offset in (('today','CLOSETODAY'),('historical','CLOSE')):
            qty=min(desired,available[bucket],selected_available[bucket]);desired-=qty
            if qty:routes.append({'native_offset':offset,'quantity':qty})
    elif desired:routes=[{'native_offset':'CLOSE','quantity':desired}]
    result={'contract_id':contract_id,'direction':direction,'current_day':current_day,'owned_today':today,'owned_historical':historical,
        'reserved':reserved,'routes':routes,'requested_reduction_quantity':target_quantity,'uncovered_target_quantity':uncovered,
        'routing_reasons':reasons,'execution_eligible':False,'source':'ORIGINAL_FILL_BUCKET_REVIEW'}
    if position_cycle_id is not None:
        result.update(position_cycle_id=position_cycle_id,cycle_owned=selected_lots,cycle_reserved=selected_reserved)
    return result|{'evidence_hash':content_hash(result)}
