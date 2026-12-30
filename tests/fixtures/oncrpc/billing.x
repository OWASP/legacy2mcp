/* Billing service used to probe legacy2mcp issue #121. */
const MAX_ACCOUNT_ID = 16;
const MAX_ACCOUNTS = 32;
const TXN_REF_LEN = 8;

enum currency { USD = 0, EUR = 1, INR = 2, JPY = 3 };
enum status_code { ST_OK = 0, ST_NOT_FOUND = 1, ST_INVALID = 2 };

typedef string account_id<MAX_ACCOUNT_ID>;
typedef opaque txn_ref[TXN_REF_LEN];
typedef hyper money_minor;
typedef string memo_text<80>;

struct address {
    string street<64>;
    string city<>;
    unsigned int zip;
};

struct account {
    account_id id;
    string name<64>;
    string notes<>;
    currency cur;
    money_minor balance;
    unsigned hyper total_paid;
    float interest_rate;
    double credit_limit;
    bool active;
    int risk_score;
    unsigned int open_invoices;
    address addr;
    int monthly_usage[12];
    unsigned int tags<8>;
    address *billing_addr;
    opaque fingerprint[5];
    opaque signature<64>;
};

union balance_result switch (status_code status) {
case ST_OK:
    money_minor balance;
case ST_NOT_FOUND:
    void;
default:
    string error<128>;
};

union lookup_result switch (status_code status) {
case ST_OK:
    account acct;
case ST_NOT_FOUND:
    void;
default:
    string message<>;
};

union payment_method switch (int kind) {
case 1:
    string card_token<32>;
case 2:
    opaque bank_ref<24>;
case 3:
    void;
default:
    string other<>;
};

struct payment_request {
    account_id id;
    money_minor amount;
    currency cur;
    txn_ref ref;
    opaque signature<64>;
    payment_method method;
    memo_text *memo;
    address *receipt_addr;
    bool send_receipt;
};

struct payment_receipt {
    unsigned hyper txn_id;
    money_minor new_balance;
    txn_ref ref;
    double fee;
};

union payment_result switch (status_code status) {
case ST_OK:
    payment_receipt receipt;
default:
    string reason<>;
};

struct list_args {
    unsigned int limit;
    string prefix<>;
};

struct account_summary {
    account_id id;
    string name<64>;
    money_minor balance;
};

struct account_list {
    account_summary items<MAX_ACCOUNTS>;
    unsigned int total;
};

struct long_statement {
    string text<>;
};

program BILLING_PROG {
    version BILLING_VERS {
        balance_result GET_BALANCE(account_id) = 1;
        lookup_result LOOKUP_ACCOUNT(account_id) = 2;
        account_list LIST_ACCOUNTS(list_args) = 3;
        payment_result POST_PAYMENT(payment_request) = 4;
        unsigned int GET_ACCOUNT_COUNT(void) = 5;
        string GET_STATEMENT(unsigned int) = 6;
        string GET_ECHO(string) = 7;
        long_statement GET_LONG_STATEMENT(unsigned int) = 8;
    } = 1;
} = 0x20000121;
