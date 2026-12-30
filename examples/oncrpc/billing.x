/* A small made-up billing service for config.template.yaml. */
const MAX_ACCOUNTS = 100;

typedef string account_id<16>;

enum status_code { ST_OK = 0, ST_NOT_FOUND = 1 };

struct account {
    account_id id;
    string name<64>;
    hyper balance_cents;
};

union account_result switch (status_code status) {
case ST_OK:
    account found;
default:
    void;
};

struct account_list {
    account items<MAX_ACCOUNTS>;
};

struct payment {
    account_id id;
    hyper amount_cents;
    string memo<80>;
};

program BILLING_PROG {
    version BILLING_VERS {
        hyper GET_BALANCE(account_id) = 1;
        account_result LOOKUP_ACCOUNT(account_id) = 2;
        account_list LIST_ACCOUNTS(void) = 3;
        status_code POST_PAYMENT(payment) = 4;
    } = 1;
} = 0x20000121;
