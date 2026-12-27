-- Apply after supabase_financial_ledger.sql. No debt is modified during installation.
begin;

alter table public.finance_debts
  add column if not exists cancelled_amount bigint not null default 0;
alter table public.finance_debts drop constraint if exists finance_debt_cancellation_consistent;
alter table public.finance_debts add constraint finance_debt_cancellation_consistent
  check (cancelled_amount between 0 and original and (cancelled_amount=0 or remaining=0));

create or replace function public.finance_change_debt_cancellation(
  p_owner bigint, p_id text, p_debt text, p_customer bigint, p_action text,
  p_expected bigint, p_previous text
) returns jsonb language plpgsql set search_path=public as $$
declare
  d finance_debts%rowtype;
  previous jsonb;
  entry jsonb;
  stamp timestamptz:=clock_timestamp();
  entry_kind text;
  affected bigint;
begin
  perform pg_advisory_xact_lock(p_owner);
  if p_action not in ('cancel','reopen') or p_action is null
      or p_id is null or p_id !~ '^DEBT-CHANGE-[a-zA-Z0-9-]+$' then
    raise exception 'Invalid debt cancellation operation';
  end if;
  select payload into previous from finance_operations where owner_id=p_owner and id=p_id;
  if found then
    if previous->>'debt_id' is distinct from p_debt
        or (previous->>'customer_id')::bigint is distinct from p_customer
        or previous->>'debt_action' is distinct from p_action
        or (previous->>'debt_amount')::bigint is distinct from p_expected
        or previous->>'previous_operation' is distinct from p_previous then
      raise exception 'Operation ID reused with different contents';
    end if;
    return jsonb_build_object('id',p_id,'duplicate',true);
  end if;
  if coalesce((select mode from finance_settings where owner_id=p_owner),'legacy')<>'active' then
    raise exception 'Financial ledger is not active';
  end if;
  perform finance_assert_balances(p_owner);

  select * into d from finance_debts where owner_id=p_owner and id=p_debt and customer_id=p_customer for update;
  if not found or d.last_operation_id is distinct from p_previous then raise exception 'Debt balance changed'; end if;
  if p_action='cancel' then
    entry_kind:='debt_cancel';
    affected:=d.remaining;
  else
    entry_kind:='debt_reopen';
    affected:=d.cancelled_amount;
  end if;
  if affected<=0 or affected is distinct from p_expected then raise exception 'Debt balance changed'; end if;
  entry:=jsonb_build_object('id',p_id,'kind',entry_kind,'occurred_at',stamp,'debt_id',d.id,
    'debt_action',p_action,'debt_amount',affected,'previous_operation',p_previous,
    'customer_id',d.customer_id,'customer_name',d.customer_name,'product',d.product,
    'product_id',d.product_id,'plan_id',d.plan_id,'plan_name',d.plan_name,
    'reference_id',case when p_action='reopen' then p_previous else d.source_operation_id end);
  insert into finance_operations(owner_id,id,kind,payload,occurred_at,customer_id,product,reference_id)
    values(p_owner,p_id,entry_kind,entry,stamp,d.customer_id,d.product,entry->>'reference_id');
  update finance_debts set remaining=case when p_action='reopen' then affected else 0 end,
    cancelled_amount=case when p_action='cancel' then affected else 0 end,last_operation_id=p_id
    where owner_id=p_owner and id=d.id;
  insert into finance_outbox(owner_id,operation_id) values(p_owner,p_id);
  return jsonb_build_object('id',p_id,'duplicate',false);
end $$;

-- A waived amount is not a collected payment and must never increase the refund limit.
create or replace function public.finance_guard_cancelled_debt_refund()
returns trigger language plpgsql set search_path=public as $$
declare waived bigint; prior_refunds bigint; original_sales bigint;
begin
  if new.kind<>'refund' or new.historical then return new; end if;
  select coalesce(sum(cancelled_amount),0) into waived
    from finance_debts where owner_id=new.owner_id and source_operation_id=new.reference_id;
  if waived=0 then return new; end if;
  select sales into original_sales from finance_operations where owner_id=new.owner_id and id=new.reference_id;
  select coalesce(sum(r.refunded),0) into prior_refunds from finance_operations r
    where r.owner_id=new.owner_id and r.reference_id=new.reference_id and r.kind='refund'
      and not exists(select 1 from finance_operations v where v.owner_id=r.owner_id
        and v.kind='reversal' and v.reference_id=r.id);
  if new.refunded+prior_refunds>original_sales-waived then
    raise exception 'Refund exceeds collected sale';
  end if;
  return new;
end $$;

drop trigger if exists finance_guard_cancelled_debt_refund on public.finance_operations;
create trigger finance_guard_cancelled_debt_refund before insert on public.finance_operations
  for each row execute function public.finance_guard_cancelled_debt_refund();

revoke all on function public.finance_change_debt_cancellation(bigint,text,text,bigint,text,bigint,text) from public,anon,authenticated;
grant execute on function public.finance_change_debt_cancellation(bigint,text,text,bigint,text,bigint,text) to service_role;
revoke all on function public.finance_guard_cancelled_debt_refund() from public,anon,authenticated;
grant execute on function public.finance_guard_cancelled_debt_refund() to service_role;

commit;
