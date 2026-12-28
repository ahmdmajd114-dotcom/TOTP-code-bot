-- Apply after supabase_codero.sql. Only future commissions enqueue messages.
begin;

create table if not exists public.codero_commission_notices (
  owner_id bigint not null,
  sale_id text not null,
  member_id bigint not null,
  amount bigint not null check(amount>0),
  status text not null default 'pending'
    check(status in ('pending','sending','sent','failed','uncertain','cancelled')),
  next_at timestamptz not null default now(),
  claimed_at timestamptz,
  message_id bigint,
  withdrawal_threshold_reached boolean not null default false,
  primary key(owner_id,sale_id),
  foreign key(owner_id,sale_id) references public.finance_operations(owner_id,id),
  foreign key(owner_id,member_id) references public.codero_members(owner_id,user_id)
);
alter table public.codero_commission_notices
  add column if not exists withdrawal_threshold_reached boolean not null default false;
create index if not exists codero_commission_notices_due
  on public.codero_commission_notices(owner_id,next_at,sale_id) where status='pending';

create or replace function public.codero_queue_commission_notice()
returns trigger language plpgsql set search_path=public as $$
declare current_balance bigint;
begin
  if new.sale_id is not distinct from old.sale_id then return new; end if;
  if old.sale_id is not null then
    update codero_commission_notices set status='cancelled'
      where owner_id=old.owner_id and sale_id=old.sale_id and status='pending';
  end if;
  if new.sale_id is not null and new.commission>0 then
    current_balance := codero_balance(new.owner_id,new.member_id);
    insert into codero_commission_notices(owner_id,sale_id,member_id,amount,withdrawal_threshold_reached)
      values(new.owner_id,new.sale_id,new.member_id,new.commission,
        current_balance>=5000 and current_balance-new.commission+old.commission<5000)
      on conflict(owner_id,sale_id) do nothing;
  end if;
  return new;
end $$;
drop trigger if exists codero_queue_commission_notice on public.codero_referrals;
create trigger codero_queue_commission_notice after update of sale_id on public.codero_referrals
  for each row execute function public.codero_queue_commission_notice();

create or replace function public.codero_claim_commission_notice(p_owner bigint)
returns jsonb language plpgsql set search_path=public as $$
declare notice codero_commission_notices;
begin
  perform pg_advisory_xact_lock(p_owner);
  -- A worker crash may have occurred after Telegram accepted the message.
  update codero_commission_notices set status='uncertain'
    where owner_id=p_owner and status='sending' and claimed_at<now()-interval '5 minutes';
  -- A reversal could have raced with a definite rate-limit response.
  update codero_commission_notices q set status='cancelled'
    where q.owner_id=p_owner and q.status='pending' and not exists(
      select 1 from codero_referrals r where r.owner_id=q.owner_id and r.sale_id=q.sale_id
    );
  update codero_commission_notices q set status='sending',claimed_at=now()
    where (q.owner_id,q.sale_id)=(
      select owner_id,sale_id from codero_commission_notices
      where owner_id=p_owner and status='pending' and next_at<=now()
      order by next_at,sale_id limit 1 for update skip locked
    ) returning * into notice;
  if not found then return null; end if;
  return to_jsonb(notice)||jsonb_build_object('balance',codero_balance(p_owner,notice.member_id));
end $$;

alter table public.codero_commission_notices enable row level security;
revoke all on public.codero_commission_notices from public,anon,authenticated;
grant select,insert,update on public.codero_commission_notices to service_role;
revoke all on function public.codero_queue_commission_notice() from public,anon,authenticated;
grant execute on function public.codero_queue_commission_notice() to service_role;
revoke all on function public.codero_claim_commission_notice(bigint) from public,anon,authenticated;
grant execute on function public.codero_claim_commission_notice(bigint) to service_role;

commit;
