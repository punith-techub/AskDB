-- Run this in your Supabase Dashboard -> SQL Editor -> New Query

DROP TABLE IF EXISTS public.orders;
DROP TABLE IF EXISTS public.users;

CREATE TABLE public.users (
  id BIGSERIAL PRIMARY KEY,
  full_name TEXT NOT NULL,
  email TEXT UNIQUE NOT NULL,
  plan TEXT NOT NULL DEFAULT 'free', -- 'free', 'pro', 'enterprise'
  country TEXT NOT NULL,
  signup_date TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE public.orders (
  id BIGSERIAL PRIMARY KEY,
  user_id BIGINT REFERENCES public.users(id) ON DELETE CASCADE,
  product TEXT NOT NULL,
  amount NUMERIC(10, 2) NOT NULL,
  status TEXT NOT NULL DEFAULT 'paid', -- 'paid', 'pending', 'refunded'
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Allow read-only access for the Supabase Anon Key (so AskDB can query it in real time)
ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Allow anon read users" ON public.users FOR SELECT TO anon USING (true);
CREATE POLICY "Allow anon read orders" ON public.orders FOR SELECT TO anon USING (true);

-- Insert 15 realistic dummy users
INSERT INTO public.users (id, full_name, email, plan, country, signup_date, is_active) VALUES
(1,  'Aarav Sharma',    'aarav.sharma@gmail.com',     'pro',        'IN', NOW() - INTERVAL '25 days', true),
(2,  'Maya Lin',        'maya.lin@acme.io',           'enterprise', 'US', NOW() - INTERVAL '20 days', true),
(3,  'Liam Carter',     'liam.carter@yahoo.com',      'free',       'UK', NOW() - INTERVAL '14 days', true),
(4,  'Priya Nair',      'priya.nair@outlook.com',     'pro',        'IN', NOW() - INTERVAL '10 days', true),
(5,  'Noah Weber',      'noah.weber@gmail.com',       'free',       'DE', NOW() - INTERVAL '9 days',  false),
(6,  'Sofia Patel',     'sofia.patel@startup.dev',    'pro',        'US', NOW() - INTERVAL '8 days',  true),
(7,  'Ethan Brooks',    'ethan.b@gmail.com',          'free',       'US', NOW() - INTERVAL '7 days',  true),
(8,  'Ananya Verma',    'ananya.v@gmail.com',         'free',       'IN', NOW() - INTERVAL '6 days',  true),
(9,  'Lucas Moreau',    'lucas.m@proton.me',          'enterprise', 'CA', NOW() - INTERVAL '5 days',  true),
(10, 'Chloe Kim',       'chloe.kim@gmail.com',        'pro',        'US', NOW() - INTERVAL '4 days',  true),
(11, 'Rohan Mehta',     'rohan.mehta@company.in',     'free',       'IN', NOW() - INTERVAL '3 days',  true),
(12, 'Emma Davis',      'emma.davis@gmail.com',       'free',       'UK', NOW() - INTERVAL '3 days',  false),
(13, 'Daniel Cho',      'daniel.cho@techcorp.com',    'pro',        'CA', NOW() - INTERVAL '2 days',  true),
(14, 'Zara Khan',       'zara.khan@gmail.com',        'free',       'IN', NOW() - INTERVAL '1 day',   true),
(15, 'Oliver Grant',    'oliver.grant@agency.co.uk',  'enterprise', 'UK', NOW() - INTERVAL '12 hours', true);

-- Insert 16 orders (users 3, 5, 7, 8, 11, 12, 14 have NO orders!)
INSERT INTO public.orders (user_id, product, amount, status, created_at) VALUES
(1,  'Pro Monthly',        29.00,  'paid',     NOW() - INTERVAL '24 days'),
(1,  'API Add-on',         15.00,  'paid',     NOW() - INTERVAL '12 days'),
(2,  'Enterprise Seat',   499.00,  'paid',     NOW() - INTERVAL '19 days'),
(2,  'Extra Storage',     120.00,  'paid',     NOW() - INTERVAL '5 days'),
(4,  'Pro Monthly',        29.00,  'paid',     NOW() - INTERVAL '9 days'),
(4,  'Pro Monthly',        29.00,  'refunded', NOW() - INTERVAL '2 days'),
(6,  'Pro Annual',        290.00,  'paid',     NOW() - INTERVAL '7 days'),
(9,  'Enterprise Seat',   499.00,  'paid',     NOW() - INTERVAL '4 days'),
(9,  'Priority Support',  199.00,  'paid',     NOW() - INTERVAL '3 days'),
(10, 'Pro Monthly',        29.00,  'paid',     NOW() - INTERVAL '3 days'),
(10, 'API Add-on',         15.00,  'pending',  NOW() - INTERVAL '1 day'),
(13, 'Pro Annual',        290.00,  'paid',     NOW() - INTERVAL '1 day'),
(15, 'Enterprise Seat',   499.00,  'paid',     NOW() - INTERVAL '6 hours');

SELECT setval('public.users_id_seq', (SELECT MAX(id) FROM public.users));
SELECT setval('public.orders_id_seq', (SELECT MAX(id) FROM public.orders));
