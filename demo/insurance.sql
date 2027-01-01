-- Synthetic insurance data for demo/database.tape. Every name is made up.
CREATE TABLE members (member_id text PRIMARY KEY, name text NOT NULL, plan text NOT NULL, city text NOT NULL);
CREATE TABLE claims (
    claim_id text PRIMARY KEY,
    member_id text REFERENCES members,
    claimed numeric(12, 2) NOT NULL,
    status text NOT NULL,
    submitted date NOT NULL
);
INSERT INTO members VALUES
    ('M-1001', 'Asha Rao', 'family', 'Pune'),
    ('M-1002', 'Diego Luna', 'basic', 'Lima'),
    ('M-1003', 'Mei Chen', 'senior', 'Taipei'),
    ('M-1004', 'Omar Haddad', 'family', 'Amman'),
    ('M-1005', 'Lena Vogel', 'basic', 'Graz');
INSERT INTO claims VALUES
    ('C-2001', 'M-1001', 1200.00, 'approved', '2026-11-02'),
    ('C-2002', 'M-1003', 21690.00, 'in review', '2026-11-15'),
    ('C-2003', 'M-1002', 340.50, 'approved', '2026-11-21'),
    ('C-2004', 'M-1004', 8750.00, 'rejected', '2026-12-01'),
    ('C-2005', 'M-1005', 2100.00, 'approved', '2026-12-09'),
    ('C-2006', 'M-1003', 560.00, 'approved', '2026-12-18');
