-- Run after supabase_codero.sql. No backfill of historical payouts.
begin;
create table if not exists public.codero_payout_notices (
  owner_id bigint not null,
  payout_id bigint not null,
  event text not null check(event in ('requested','paid')),
  status text not null default 'pending'
    check(status in ('pending','sending','sent','failed','uncertain','cancelled')),
  next_at timestamptz not null default now(),
  claimed_at timestamptz,
  message_id bigint,
  primary key(owner_id,payout_id,event),
  foreign key(owner_id,payout_id) references public.codero_payouts(owner_id,id)
);
create index if not exists codero_payout_notices_due
  on public.codero_payout_notices(owner_id,next_at) where status='pending';

create or replace function public.codero_queue_payout_notice()
returns trigger language plpgsql set search_path=public as $$
begin
  if tg_op='UPDATE' then
    if old.status=new.status then return new; end if;
    update codero_payout_notices set status='cancelled'
      where owner_id=new.owner_id and payout_id=new.id and status='pending';
  end if;
  if (tg_op='INSERT' and new.status='pending') or new.status='paid' then
    insert into codero_payout_notices(owner_id,payout_id,event)
      values(new.owner_id,new.id,case when new.status='paid' then 'paid' else 'requested' end)
      on conflict do nothing;
  end if;
  return new;
end $$;
drop trigger if exists codero_queue_payout_notice on public.codero_payouts;
create trigger codero_queue_payout_notice after insert or update of status on public.codero_payouts
  for each row execute function public.codero_queue_payout_notice();

create or replace function public.codero_claim_payout_notice(p_owner bigint, p_id bigint default null)
returns jsonb language plpgsql set search_path=public as $$
declare n codero_payout_notices; w codero_payouts;
begin
  perform pg_advisory_xact_lock(p_owner);
  update codero_payout_notices set status='uncertain'
    where owner_id=p_owner and status='sending' and claimed_at<now()-interval '5 minutes';
  select * into n from codero_payout_notices
    where owner_id=p_owner and status='pending' and next_at<=now() and (p_id is null or payout_id=p_id)
    order by next_at,payout_id limit 1 for update skip locked;
  if not found then return null; end if;
  select * into strict w from codero_payouts where owner_id=p_owner and id=n.payout_id;
  -- A rate-limited message can return to pending after cancellation or reversal.
  if (n.event='requested' and w.status<>'pending') or (n.event='paid' and w.status<>'paid') then
    update codero_payout_notices set status='cancelled'
      where owner_id=p_owner and payout_id=n.payout_id and event=n.event;
    return null;
  end if;
  update codero_payout_notices set status='sending',claimed_at=now()
    where owner_id=p_owner and payout_id=n.payout_id and event=n.event returning * into n;
  return to_jsonb(n)||jsonb_build_object('amount',w.amount,'member_id',w.member_id);
end $$;

alter table public.codero_payout_notices enable row level security;
revoke all on public.codero_payout_notices from public,anon,authenticated;
grant select,insert,update on public.codero_payout_notices to service_role;
revoke all on function public.codero_queue_payout_notice() from public,anon,authenticated;
revoke all on function public.codero_claim_payout_notice(bigint,bigint) from public,anon,authenticated;
grant execute on function public.codero_claim_payout_notice(bigint,bigint) to service_role;
commit;
