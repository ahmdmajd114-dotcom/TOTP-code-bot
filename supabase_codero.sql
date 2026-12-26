-- Install after supabase_financial_ledger.sql. This does not activate the ledger.
begin;
create table if not exists public.codero_members (
  owner_id bigint not null, user_id bigint not null, code text not null,
  active boolean not null default true, joined_at timestamptz not null default now(),
  primary key(owner_id,user_id), unique(owner_id,code)
);
create table if not exists public.codero_referrals (
  owner_id bigint not null, customer_id bigint not null, member_id bigint not null,
  sale_id text, commission bigint not null default 0 check(commission>=0),
  primary key(owner_id,customer_id), unique(owner_id,sale_id),
  foreign key(owner_id,member_id) references public.codero_members(owner_id,user_id),
  foreign key(owner_id,sale_id) references public.finance_operations(owner_id,id),
  check(customer_id<>member_id)
);
create index if not exists codero_referrals_member on public.codero_referrals(owner_id,member_id);
create table if not exists public.codero_payouts (
  owner_id bigint not null, id bigint generated always as identity, member_id bigint not null,
  amount bigint not null check(amount>=5000),
  request_key bigint not null,
  status text not null default 'pending' check(status in ('pending','processing','paid','cancelled','reversed')),
  created_at timestamptz not null default now(),
  primary key(owner_id,id), unique(owner_id,member_id,request_key),
  foreign key(owner_id,member_id) references public.codero_members(owner_id,user_id)
);
create unique index if not exists codero_single_pending_payout
  on public.codero_payouts(owner_id,member_id) where status in ('pending','processing');

create or replace function public.codero_balance(p_owner bigint,p_user bigint)
returns bigint language sql stable set search_path=public as $$
  select coalesce((select sum(commission) from codero_referrals where owner_id=p_owner and member_id=p_user),0)
    - coalesce((select sum(amount) from codero_payouts where owner_id=p_owner and member_id=p_user
      and status in ('pending','processing','paid')),0)
$$;

create or replace function public.codero_join(p_owner bigint,p_user bigint,p_username text)
returns jsonb language plpgsql set search_path=public as $$
declare m codero_members; base text; candidate text;
begin
  perform pg_advisory_xact_lock(p_owner);
  select * into m from codero_members where owner_id=p_owner and user_id=p_user;
  if found then return to_jsonb(m); end if;
  base:=left(regexp_replace(lower(coalesce(p_username,'')),'[^a-z0-9_]','','g'),32);
  candidate:=coalesce(nullif(base,''),'u'||p_user)||'_medbox.codero';
  if exists(select 1 from codero_members where owner_id=p_owner and code=candidate) then
    base:=coalesce(nullif(base,''),'user')||'_'||p_user;
    candidate:=base||'_medbox.codero';
    while exists(select 1 from codero_members where owner_id=p_owner and code=candidate) loop
      base:='_'||base;
      candidate:=base||'_medbox.codero';
    end loop;
  end if;
  insert into codero_members(owner_id,user_id,code) values(p_owner,p_user,candidate) returning * into m;
  return to_jsonb(m);
end $$;

create or replace function public.codero_claim(p_owner bigint,p_user bigint,p_code text)
returns text language plpgsql set search_path=public as $$
declare m codero_members; r codero_referrals;
begin
  perform pg_advisory_xact_lock(p_owner);
  select * into r from codero_referrals where owner_id=p_owner and customer_id=p_user;
  if r.sale_id is not null then return 'used'; end if;
  select * into m from codero_members where owner_id=p_owner and code=lower(p_code) and active;
  if not found then return 'invalid'; end if;
  if m.user_id=p_user then return 'self'; end if;
  if r.member_id=m.user_id then return 'ok'; end if;
  if r.member_id is not null and exists(select 1 from codero_members where owner_id=p_owner and user_id=r.member_id and active) then
    return 'locked';
  end if;
  insert into codero_referrals(owner_id,customer_id,member_id) values(p_owner,p_user,m.user_id)
    on conflict(owner_id,customer_id) do update set member_id=excluded.member_id;
  return 'ok';
end $$;

create or replace function public.codero_quote(p_owner bigint,p_customer bigint)
returns text language sql stable set search_path=public as $$
  select m.code from codero_referrals r join codero_members m
    on m.owner_id=r.owner_id and m.user_id=r.member_id
  where r.owner_id=p_owner and r.customer_id=p_customer and r.sale_id is null and m.active
$$;

-- Trigger runs in the ledger transaction, so an invalid referral rolls back the receipt.
create or replace function public.codero_finance_effect()
returns trigger language plpgsql set search_path=public as $$
declare r codero_referrals; w codero_payouts; original bigint; payout_id bigint;
begin
  if new.historical then return new; end if;
  if new.payload ? 'codero_code' then
    select * into r from codero_referrals where owner_id=new.owner_id and customer_id=new.customer_id for update;
    if not found or r.sale_id is not null or new.payload->>'codero_code' is null or public.codero_quote(new.owner_id,new.customer_id)
      is distinct from new.payload->>'codero_code' then
      raise exception 'Codero referral is invalid or already used';
    end if;
    if coalesce(new.payload->>'quoted_sales','') !~ '^[0-9]+$' then raise exception 'Invalid Codero payment'; end if;
    original:=(new.payload->>'quoted_sales')::bigint;
    if new.kind<>'sale' or new.sales<=0 or new.cash_in<>new.sales
      or new.sales<>original-original/5 or coalesce((new.payload->>'discount')::bigint,0)<>original/5
      or new.payload ? 'correction_of'
      or coalesce((new.payload->>'credit_used')::bigint,0)+coalesce((new.payload->>'credit_added')::bigint,0)
         +coalesce((new.payload->>'new_debt')::bigint,0)+coalesce((new.payload->>'fee')::bigint,0)<>0
      or jsonb_array_length(coalesce(new.payload->'settlements','[]'))<>0 then
      raise exception 'Invalid Codero payment';
    end if;
    update codero_referrals set sale_id=new.id,commission=new.cash_in/5
      where owner_id=new.owner_id and customer_id=new.customer_id;
  elsif new.payload ? 'codero_payout_id' then
    payout_id:=(new.payload->>'codero_payout_id')::bigint;
    select * into w from codero_payouts where owner_id=new.owner_id and id=payout_id for update;
    if not found or w.status<>'processing' or new.kind<>'expense' or new.id<>'EXP-CODERO-'||w.id
       or new.cash_out<>w.amount or new.payload->'payments'<>jsonb_build_array(jsonb_build_object('wallet','ماستر','amount',w.amount)) then
      raise exception 'Invalid Codero payout';
    end if;
    update codero_payouts set status='paid' where owner_id=new.owner_id and id=payout_id;
  elsif new.kind='reversal' then
    select * into r from codero_referrals where owner_id=new.owner_id and sale_id=new.reference_id for update;
    if found then
      if new.payload->>'description' is null then
        raise exception 'Use a separate reversal for a Codero sale';
      end if;
      if public.codero_balance(new.owner_id,r.member_id)<r.commission then
        raise exception 'Codero commission already reserved or paid';
      end if;
      update codero_referrals set sale_id=null,commission=0 where owner_id=new.owner_id and customer_id=r.customer_id;
    end if;
    if new.reference_id like 'EXP-CODERO-%' then
      if new.payload->>'description' is null then raise exception 'Use a separate reversal for a Codero payout'; end if;
      update codero_payouts set status='reversed'
        where owner_id=new.owner_id and 'EXP-CODERO-'||id=new.reference_id and status='paid';
    end if;
  end if;
  return new;
end $$;
drop trigger if exists codero_finance_effect on public.finance_operations;
create trigger codero_finance_effect after insert on public.finance_operations
  for each row execute function public.codero_finance_effect();

create or replace function public.codero_payout(p_owner bigint,p_user bigint,p_action text,p_id bigint default null,p_amount bigint default null,p_key bigint default null)
returns jsonb language plpgsql set search_path=public as $$
declare w codero_payouts; available bigint;
begin
  perform pg_advisory_xact_lock(p_owner);
  if p_action='request' then
    if not exists(select 1 from codero_members where owner_id=p_owner and user_id=p_user) then return null; end if;
    if p_key is null then return null; end if;
    select * into w from codero_payouts where owner_id=p_owner and member_id=p_user and request_key=p_key;
    if found then return to_jsonb(w); end if;
    select * into w from codero_payouts where owner_id=p_owner and member_id=p_user and status in ('pending','processing');
    if found then return to_jsonb(w); end if;
    available:=codero_balance(p_owner,p_user);
    p_amount:=coalesce(p_amount,available);
    if p_amount<5000 or p_amount>available then return null; end if;
    insert into codero_payouts(owner_id,member_id,amount,request_key) values(p_owner,p_user,p_amount,p_key) returning * into w;
  else
    select * into w from codero_payouts where owner_id=p_owner and id=p_id;
    if not found then return null; end if;
    if (p_action='cancel' and w.status='pending' and p_user=w.member_id)
       or (p_action='cancelowner' and p_user=p_owner and w.status='pending')
       or (p_action='reject' and p_user=p_owner and w.status='processing') then
      update codero_payouts set status='cancelled' where owner_id=p_owner and id=p_id returning * into w;
    elsif p_action='begin' and p_user=p_owner and w.status='pending' then
      update codero_payouts set status='processing' where owner_id=p_owner and id=p_id returning * into w;
    elsif p_action='pay' and p_user=p_owner and w.status='processing' then
      perform finance_post(p_owner,jsonb_build_object('id','EXP-CODERO-'||w.id,'kind','expense',
        'occurred_at',now(),'product','عمولات كوديرو','description','طلب سحب كوديرو #'||w.id,
        'source','codero','codero_payout_id',w.id,
        'payments',jsonb_build_array(jsonb_build_object('wallet','ماستر','amount',w.amount))));
      select * into w from codero_payouts where owner_id=p_owner and id=p_id;
    elsif p_user<>p_owner and (p_user<>w.member_id or p_action<>'cancel') then
      return null;
    end if;
  end if;
  return to_jsonb(w);
end $$;

do $$ declare t text; f regprocedure;
begin
  foreach t in array array['codero_members','codero_referrals','codero_payouts'] loop
    execute format('alter table public.%I enable row level security',t);
    execute format('revoke all on public.%I from public, anon, authenticated',t);
    execute format('grant all on public.%I to service_role',t);
  end loop;
  grant usage,select on sequence public.codero_payouts_id_seq to service_role;
  for f in select oid::regprocedure from pg_proc where pronamespace='public'::regnamespace and proname like 'codero_%' loop
    execute format('revoke all on function %s from public, anon, authenticated',f);
    execute format('grant execute on function %s to service_role',f);
  end loop;
end $$;
commit;
