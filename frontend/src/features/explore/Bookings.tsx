import {useEffect, useRef, useState} from 'react';
import {useLanguage} from '../../language';
import {
  bookingRequest, pollBooking, submitHold, type BookingJob, type BookingReceipt
} from '../../api/booking-requests';
import './bookings.css';

type Session = {id:string;title:string;venue:string;starts_at:string;opens_at:string;opened:boolean;remaining:number};
type State = 'pending'|'confirmed'|'cancelled'|'expired';
type Reservation = {id:string;event_id:string;status:State;expires_at:string;title:string;starts_at:string};
type Catalog = {enabled:boolean;async_enabled?:boolean;items:Session[]};
type Account = {
  items:Reservation[];
  notifications:{message_id:string;reservation_id:string;status:State;occurred_at:string}[];
  queued?:BookingJob[];
};
type Action = {eventId:string}|{path:string}|{receipt:BookingReceipt};

export default function Bookings() {
  const {language} = useLanguage();
  const t = (en:string,zh:string)=>language==='en'?en:zh;
  const date = (value:string)=>new Date(value).toLocaleString(language==='en'?'en-HK':'zh-HK',
    {timeZone:'Asia/Hong_Kong',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
  const label:Record<State,string> = {
    pending:t('On hold','已留位'), confirmed:t('Confirmed','已確認'),
    cancelled:t('Cancelled','已取消'), expired:t('Expired','已逾時')
  };
  const [catalog,setCatalog] = useState<Catalog|null>(null);
  const [account,setAccount] = useState<Account|null>(null);
  const [code,setCode] = useState('');
  const [error,setError] = useState('');
  const [busy,setBusy] = useState(false);
  const [jobs,setJobs] = useState<BookingJob[]>([]);
  const [paused,setPaused] = useState(false);
  const actionController = useRef<AbortController|null>(null);
  const pollController = useRef<AbortController|null>(null);
  const keys = useRef(new Map<string,string>());
  const errors:Record<string,string> = {
    invalid_member_code:t('Check your private access code.','請核對私人會員碼。'),
    already_reserved:t('You already have a seat. Refresh your bookings.','你已留位，請更新預約。'),
    seats_in_flight:t('Seats are being held. Try again shortly.','其他人正留位，請稍後再試。'),
    sold_out:t('This session is full.','呢場已額滿。'),
    invalid_transition:t('Your booking changed. Refresh to see its status.','預約有變，請更新狀態。'),
    async_booking_disabled:t('Queued requests are paused. Refresh to see current options.','暫停接受排隊申請。請更新查看可用選項。'),
    booking_queue_unavailable:t('The queue is temporarily unavailable. Try again shortly.','暫時未能排隊，請稍後再試。'),
    queue_timeout:t('Your request timed out before a seat was held. You can try again.','申請已逾時，未能留位。請重新申請。'),
    processing_failed:t('We could not hold your seat. Please try again.','未能留位，請再試。'),
    member_revoked:t('This member code is no longer active.','此會員碼已失效。'),
    already_queued:t('Your request is already queued. Refresh to check it.','申請已排隊，請更新查看進度。'),
    request_not_found:t('We could not find your request. Refresh your bookings.','找不到申請，請更新預約紀錄。'),
    not_open:t('This session is not open for booking.','此場次暫未接受預約。'),
    event_not_found:t('This session is no longer available.','此場次已下架。'),
    check_later:t('Still waiting for a result. Refresh to check again.','尚未收到結果，請稍後更新查看進度。'),
    rate_limited:t('Please wait before trying again.','請稍後再試。')
  };

  useEffect(()=>{
    const ctrl=new AbortController();
    bookingRequest<Catalog>('events',ctrl.signal)
      .then(data=>{if(!ctrl.signal.aborted)setCatalog(data);})
      .catch(()=>{if(!ctrl.signal.aborted)setError('unavailable');});
    return ()=>{
      ctrl.abort();
      actionController.current?.abort();
      pollController.current?.abort();
    };
  },[]);

  function signOut() {
    pollController.current?.abort();
    setAccount(null);
    setCode('');
    keys.current.clear();
    setJobs([]);
    setPaused(false);
    setError('');
  }

  async function update(action?:Action) {
    if(actionController.current)return;
    pollController.current?.abort();
    const ctrl = new AbortController();
    actionController.current=ctrl;
    setBusy(true);
    setPaused(false);
    setError('');
    try {
      let receipt:BookingReceipt|null=null;
      if(action && 'eventId' in action) {
        receipt=await submitHold(action.eventId,!!catalog?.async_enabled,keys.current,ctrl.signal,code);
        if(ctrl.signal.aborted)return;
        if(receipt?.status==='queued') {
          const job={event_id:receipt.event_id,request_id:receipt.request_id};
          setJobs(old=>[...old.filter(j=>j.event_id!==job.event_id),job]);
          return;
        }
        keys.current.delete(action.eventId);
      } else if(action && 'path' in action) {
        await bookingRequest(action.path,ctrl.signal,code,'POST');
      } else if(action && 'receipt' in action) {
        receipt=action.receipt;
        keys.current.delete(receipt.event_id);
      }
      if(receipt?.status==='failed')setError(receipt.error||'processing_failed');
      if(code) {
        const data=await bookingRequest<Account>('me',ctrl.signal,code);
        if(ctrl.signal.aborted)return;
        setAccount(data);
        const active=new Set(data.items.filter(r=>r.status==='pending'||r.status==='confirmed')
          .map(row=>row.event_id));
        for(const id of active)keys.current.delete(id);
        setJobs(old=>{
          const pending=new Map([...old,...(data.queued??[])].map(job=>[job.event_id,job]));
          return [...pending.values()].filter(job=>!active.has(job.event_id)
            && job.request_id!==receipt?.request_id);
        });
      }
      const data=await bookingRequest<Catalog>('events',ctrl.signal);
      if(!ctrl.signal.aborted)setCatalog(data);
    } catch(e) {
      if(ctrl.signal.aborted)return;
      const reason=e instanceof Error?e.message:'unavailable';
      if(reason==='invalid_member_code')signOut();
      else setPaused(true);
      setError(reason);
    } finally {
      if(!ctrl.signal.aborted)setBusy(false);
      if(actionController.current===ctrl)actionController.current=null;
    }
  }

  const nextJob=jobs[0];
  useEffect(()=>{
    if(!nextJob || !account || busy || paused)return;
    const ctrl=new AbortController();
    pollController.current=ctrl;
    pollBooking(nextJob.request_id,code,ctrl.signal).then(receipt=>{
      if(ctrl.signal.aborted)return;
      if(receipt)void update({receipt});
      else {
        setPaused(true);
        setError('check_later');
      }
    }).catch(e=>{
      if(ctrl.signal.aborted)return;
      if(e instanceof Error && e.message==='invalid_member_code')signOut();
      else setPaused(true);
      setError(e instanceof Error?e.message:'unavailable');
    });
    return ()=>ctrl.abort();
  },[nextJob,account,busy,paused,code]);

  if(catalog?.enabled===false || (!catalog && !error))return null;

  return <section className="booking-list" aria-busy={busy}>
    <header>
      <h2>{t('Book with HK Pet Map','平台活動預約')}</h2>
      <button type="button" disabled={busy} onClick={()=>void update()}>{t('Refresh','更新')}</button>
    </header>
    {!account?<form onSubmit={e=>{e.preventDefault();void update();}}>
      <input type="password" autoComplete="off" aria-label={t('Private access code','私人會員碼')}
        placeholder={t('Private access code','私人會員碼')} required disabled={busy} value={code}
        onChange={e=>{keys.current.clear();setCode(e.target.value.trim());}}/>
      <button className="reserve" disabled={busy||!code}>{t('Sign in','登入')}</button>
    </form>:<button type="button" disabled={busy} onClick={signOut}>{t('Sign out','登出')}</button>}
    {error && <p role="alert">{errors[error]||t('Could not verify the result. Refresh before retrying.','未能確認結果，請先更新再試。')}</p>}
    {account?.items.filter(r=>['pending','confirmed'].includes(r.status)&&Date.parse(r.starts_at)>Date.now()).map(r=>
      <article key={r.id}>
        <strong>{r.title}</strong>
        <span>{label[r.status]} · {date(r.starts_at)}</span>
        {r.status==='pending' && <small>{t('Confirm by ','請於以下時間前確認 ')}{date(r.expires_at)}</small>}
        <div>
          {r.status==='pending' && <button type="button" className="reserve" disabled={busy}
            onClick={()=>void update({path:'reservations/'+r.id+'/confirm'})}>{t('Confirm','確認預約')}</button>}
          <button type="button" disabled={busy} onClick={()=>void update({path:'reservations/'+r.id+'/cancel'})}>{t('Cancel booking','取消預約')}</button>
        </div>
      </article>)}
    {catalog?.items.filter(s=>!account?.items.some(r=>r.event_id===s.id&&['pending','confirmed'].includes(r.status))).map(s=>
      <article key={s.id}>
        <strong>{s.title}</strong>
        <span>{s.venue} · {date(s.starts_at)}</span>
        <small>{s.opened?t(s.remaining+' seats left','剩餘 '+s.remaining+' 個名額'):t('Opens ','開始報名 ')+date(s.opens_at)}</small>
        {account && (jobs.some(job=>job.event_id===s.id)
          ? <span role="status">{t('Queued · Your seat is not held yet.','申請排隊中，尚未留位。')}</span>
          : <button type="button" className="reserve" disabled={busy||!s.opened||s.remaining<1}
              onClick={()=>void update({eventId:s.id})}>
              {catalog.async_enabled?t('Request a hold','申請留位'):t('Hold a seat','暫留名額')}
            </button>)}
      </article>)}
    {catalog?.items.length===0 && <p>{t('No upcoming sessions.','暫時未有新場次。')}</p>}
    {account && <details><summary>{t('Booking history','預約紀錄')}</summary>
      {account.items.map(r=><p key={r.id}>{r.title} · {date(r.starts_at)} · {label[r.status]}</p>)}
      {!account.items.length && <p>{t('No bookings yet.','暫時未有預約。')}</p>}
    </details>}
    {!!account?.notifications.length && <details>
      <summary>{t('Notifications','站內通知')}</summary>
      {account.notifications.map(n=><p key={n.message_id}>
        {account.items.find(r=>r.id===n.reservation_id)?.title||t('Reservation','預約')} · {label[n.status]} · {date(n.occurred_at)}
      </p>)}
    </details>}
  </section>;
}
