"""
What the PHP analyzer knows about PHP itself and the libraries it recognises.

PHP function, method and class names ignore case, so every entry is lower-case.
A name belongs in one of the "inert" tables only if calling it changes nothing
outside the request: a call that is in no table is reported as unresolved.
"""

from __future__ import annotations


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# -- library classes ---------------------------------------------------------

# Full class name -> the role that says what its methods do (`_on_<role>` in php.py).
EXTERNAL_TYPES = {
    "pdo": "db", "mysqli": "db", "illuminate\\database\\connection": "db",
    "illuminate\\database\\connectioninterface": "db", "doctrine\\dbal\\connection": "db",
    "pdostatement": "statement", "mysqli_stmt": "statement", "mysqli_result": "statement",
    "illuminate\\database\\eloquent\\builder": "builder", "illuminate\\database\\query\\builder": "builder",
    "illuminate\\support\\collection": "collection", "illuminate\\database\\eloquent\\collection": "collection",
    "illuminate\\pagination\\lengthawarepaginator": "collection", "illuminate\\pagination\\paginator": "collection",
    "illuminate\\contracts\\pagination\\lengthawarepaginator": "collection",
    "illuminate\\http\\request": "request", "symfony\\component\\httpfoundation\\request": "request",
    "illuminate\\foundation\\http\\formrequest": "request", "illuminate\\http\\uploadedfile": "upload",
    "symfony\\component\\httpfoundation\\file\\uploadedfile": "upload",
    "guzzlehttp\\client": "http", "guzzlehttp\\clientinterface": "http", "psr\\http\\client\\clientinterface": "http",
    "symfony\\contracts\\httpclient\\httpclientinterface": "http", "illuminate\\http\\client\\factory": "http",
    "illuminate\\http\\client\\pendingrequest": "http",
    "symfony\\component\\mailer\\mailerinterface": "mailer", "symfony\\component\\mailer\\mailer": "mailer",
    "illuminate\\contracts\\mail\\mailer": "mailer", "phpmailer\\phpmailer\\phpmailer": "mailer",
    "phpmailer": "mailer", "swift_mailer": "mailer",
    "doctrine\\orm\\entitymanagerinterface": "entities", "doctrine\\orm\\entitymanager": "entities",
    "doctrine\\persistence\\objectmanager": "entities", "doctrine\\persistence\\managerregistry": "entities",
    "doctrine\\common\\persistence\\objectmanager": "entities",
    "doctrine\\common\\persistence\\managerregistry": "entities",
    "doctrine\\orm\\querybuilder": "dql", "doctrine\\orm\\query": "dql",
    "illuminate\\contracts\\bus\\dispatcher": "bus", "illuminate\\contracts\\queue\\queue": "bus",
    "symfony\\component\\messenger\\messagebusinterface": "bus",
    "phpamqplib\\channel\\amqpchannel": "amqp", "phpamqplib\\connection\\amqpstreamconnection": "amqp",
    "phpamqplib\\connection\\amqpsslconnection": "amqp", "phpamqplib\\connection\\abstractconnection": "amqp",
    "illuminate\\contracts\\filesystem\\filesystem": "storage", "illuminate\\filesystem\\filesystem": "storage",
    "illuminate\\contracts\\cache\\repository": "cache", "illuminate\\contracts\\auth\\guard": "auth",
    "illuminate\\contracts\\hashing\\hasher": "hash",
    # Values and builders of a response or a message: none of their methods has an effect.
    **dict.fromkeys((
        "datetime", "datetimeimmutable", "datetimeinterface", "datetimezone", "dateinterval", "dateperiod",
        "carbon\\carbon", "carbon\\carbonimmutable", "illuminate\\support\\carbon", "illuminate\\support\\str",
        "illuminate\\support\\stringable", "illuminate\\support\\arr", "illuminate\\validation\\rule",
        "illuminate\\http\\response", "illuminate\\http\\jsonresponse", "illuminate\\http\\redirectresponse",
        "illuminate\\contracts\\view\\factory", "illuminate\\view\\view",
        "illuminate\\contracts\\routing\\responsefactory",
        "symfony\\component\\httpfoundation\\response", "symfony\\component\\httpfoundation\\jsonresponse",
        "symfony\\component\\httpfoundation\\redirectresponse", "symfony\\component\\httpfoundation\\cookie",
        "symfony\\component\\httpfoundation\\binaryfileresponse",
        "symfony\\component\\httpfoundation\\session\\sessioninterface",
        "symfony\\component\\httpfoundation\\requeststack", "symfony\\component\\form\\forminterface",
        "symfony\\component\\validator\\validator\\validatorinterface",
        "symfony\\component\\serializer\\serializerinterface",
        "symfony\\component\\routing\\generator\\urlgeneratorinterface",
        "symfony\\component\\mime\\email", "symfony\\component\\mime\\address",
        "symfony\\bridge\\twig\\mime\\templatedemail", "swift_message", "twig\\environment",
        "psr\\log\\loggerinterface", "monolog\\logger", "phpamqplib\\message\\amqpmessage",
        "arrayobject", "arrayiterator", "splobjectstorage", "splstack", "splqueue", "stdclass", "numberformatter",
        "intldateformatter",
    ), "value"),
}

# Library class that a class in the repo extends -> what it inherits.
EXTERNAL_BASES = {
    "illuminate\\database\\eloquent\\model": "model", "illuminate\\foundation\\auth\\user": "model",
    "illuminate\\database\\eloquent\\relations\\pivot": "model", "eloquent": "model",
    "mongodb\\laravel\\eloquent\\model": "model", "jenssegers\\mongodb\\eloquent\\model": "model",
    "illuminate\\routing\\controller": "controller",
    "symfony\\bundle\\frameworkbundle\\controller\\abstractcontroller": "controller",
    "symfony\\bundle\\frameworkbundle\\controller\\controller": "controller",
    "illuminate\\console\\command": "command", "illuminate\\foundation\\http\\formrequest": "request",
    "doctrine\\bundle\\doctrinebundle\\repository\\serviceentityrepository": "repository",
    "doctrine\\orm\\entityrepository": "repository",
    "illuminate\\mail\\mailable": "value", "illuminate\\notifications\\notification": "value",
    "illuminate\\http\\resources\\json\\jsonresource": "value",
    "illuminate\\http\\resources\\json\\resourcecollection": "value",
}

# Laravel facade -> role. `Event` and `Schema` are left out on purpose: a
# listener can do anything, and a schema change is not a call to wave through.
FACADES = {
    "db": "db", "http": "http", "mail": "mailer", "queue": "bus", "bus": "bus", "storage": "storage",
    "file": "storage", "auth": "auth", "hash": "hash", "cache": "cache", "request": "request",
    "notification": "notify", "password": "passwords", "artisan": "artisan", "app": "container",
    **dict.fromkeys(("log", "session", "cookie", "url", "view", "response", "redirect", "config", "lang",
                     "validator", "gate", "crypt", "route", "schedule", "blade", "vite", "ratelimiter"), "value"),
}

# Laravel's global functions -> role of what they return ("" when not known).
LARAVEL_HELPERS = {
    **dict.fromkeys(("view", "response", "redirect", "back", "session", "now", "today", "logger", "cookie",
                     "validator", "url", "to_route", "optional", "str", "info", "report", "abort", "abort_if",
                     "abort_unless", "throw_if", "throw_unless"), "value"),
    **dict.fromkeys(("route", "action", "asset", "secure_url", "secure_asset", "mix", "vite", "trans", "__",
                     "trans_choice", "e", "csrf_token", "csrf_field", "method_field", "blank", "filled",
                     "class_basename", "base_path", "app_path", "storage_path", "public_path", "resource_path",
                     "database_path", "config_path", "encrypt", "old"), "scalar"),
    **dict.fromkeys(("config", "env", "data_get", "data_set", "data_fill", "head", "last", "value"), ""),
    "request": "request", "auth": "auth", "collect": "collection", "cache": "cache",
}

# -- Laravel queries -----------------------------------------------------------

# Methods that run a query -> what they return.
BUILDER_READ = {
    **dict.fromkeys(("get", "all", "paginate", "simplepaginate", "cursorpaginate", "cursor", "lazy", "lazybyid",
                     "findmany", "chunk", "chunkbyid", "each", "eachbyid", "pluck"), "rows"),
    **dict.fromkeys(("first", "find", "findorfail", "firstorfail", "sole", "firstwhere", "findor", "firstor",
                     "findornew", "firstornew"), "row"),
    **dict.fromkeys(("value", "count", "sum", "avg", "average", "min", "max", "exists", "doesntexist",
                     "solevalue"), "value"),
}
BUILDER_WRITE = _words("""
    create createmany createquietly forcecreate forcecreatequietly insert insertgetid insertorignore insertusing
    update updatequietly updateorcreate updateorinsert upsert increment decrement incrementeach decrementeach
    incrementquietly decrementquietly firstorcreate createorfirst save savequietly saveorfail savemany push
    pushquietly touch touchquietly delete deletequietly deleteorfail forcedelete forcedeletequietly destroy
    forcedestroy truncate restore restorequietly attach detach sync syncwithoutdetaching syncwithpivotvalues toggle
    updateexistingpivot
""")
# Names that remove rows, spelled the way the delete rule in risk/rules.py reads them.
DELETE_ALIASES = {
    "forcedelete": "delete", "forcedeletequietly": "delete", "deletequietly": "delete", "deleteorfail": "delete",
    "forcedestroy": "delete", "detach": "delete",
}
BUILDER_FLUENT = _words("""
    query newquery on with without withonly withcount withsum withavg withmin withmax withexists withtrashed
    onlytrashed withouttrashed withoutglobalscope withoutglobalscopes withpivot withtimestamps withdefault as using
    where orwhere wherehas orwherehas wheredoesnthave wheredoesnthavemorph wherehasmorph withwherehas has orhas
    doesnthave when unless tap select selectraw addselect selectsub distinct from fromsub fromraw join joinsub
    leftjoin leftjoinsub rightjoin crossjoin on oron groupby groupbyraw having havingraw orhaving orderby orderbydesc
    orderbyraw latest oldest inrandomorder reorder limit take skip offset forpage union unionall lockforupdate
    sharedlock usewritepdo connection make getquery tobase associate dissociate latestofmany oldestofmany ofmany
""")

# Query methods that run a closure they are given.
BUILDER_CALLBACK = _words("""
    when unless tap chunk chunkbyid each eachbyid firstor findor wherehas orwherehas wheredoesnthave withwherehas
    wherehasmorph wheredoesnthavemorph joinsub join leftjoin withglobalscope
""")

# Eloquent instance methods that only touch the object in memory -> True when
# they return the model itself.
MODEL_INERT = {
    **dict.fromkeys(("fill", "forcefill", "setattribute", "setrelation", "makehidden", "makevisible", "append",
                     "replicate", "syncoriginal", "withoutrelations"), True),
    **dict.fromkeys(("toarray", "tojson", "only", "except", "getkey", "getkeyname", "getroutekey", "gettable",
                     "getattribute", "getattributes", "getoriginal", "getchanges", "isdirty", "isclean", "waschanged",
                     "relationloaded", "getrelation", "is", "isnot", "trashed", "can", "cannot", "cant", "getmorphclass",
                     "getauthidentifier", "getfillable", "creating", "created", "updating", "updated", "saving", "saved",
                     "deleting", "deleted", "addglobalscope", "observe", "booted", "boot"), False),
}

COLLECTION_ELEMENT = _words("first last firstwhere firstorfail find sole pop shift random get")
COLLECTION_SAME = _words("""
    filter reject where wherein wherenotin wherenull wherenotnull wherebetween sortby sortbydesc sort sortdesc
    sortkeys unique values take skip slice reverse shuffle each tap when unless merge concat push prepend put forget
    diff intersect only except makehidden makevisible append withquerystring appends through oneachside splice
    withpath fragment keyby nth forpage
""")
COLLECTION_INERT = COLLECTION_ELEMENT | COLLECTION_SAME | _words("""
    map mapwithkeys mapinto mapspread maptogroups flatmap pluck groupby chunk collapse flatten flip zip combine
    partition split pipe reduce sum avg average min max median mode count countby isempty isnotempty contains
    containsstrict doesntcontain some every has hasany search implode join keys toarray tojson all collect items total
    links currentpage lastpage perpage hasmorepages nextpageurl previouspageurl url getcollection setcollection
    transform crossjoin pad range times wrap lazy modelkeys add getiterator firstitem lastitem
""")

# The same for the other roles, where only a few methods do.
CALLBACK_METHODS = {
    "db": _words("transaction listen"),
    "value": _words("stream streamdownload eventstream pipe tap when unless after macro composer creator"),
    "http": _words("throw retry"),
    "request": _words("whenhas whenfilled"),
    "command": _words("withprogressbar"),
    "controller": _words("stream"),
}
# Collection methods that never call back what they are given.
COLLECTION_PLAIN = _words("""
    take skip slice push put prepend add forget merge concat diff intersect only except pluck implode join has hasany
    forpage nth chunk zip combine pad range appends links withpath fragment setcollection wherein wherenotin
    wherenull makehidden makevisible append random split url items total get all toarray tojson count
""")

# -- other library methods -------------------------------------------------------

DB_INERT = _words("""
    transaction raw begintransaction rollback intransaction lastinsertid insert_id setattribute getattribute errorcode
    errorinfo quote real_escape_string escape_string set_charset select_db close begin_transaction autocommit
    stmt_init next_result more_results store_result use_result ping options real_connect character_set_name
    getpdo getdatabasename enablequerylog getquerylog listen quoteidentifier getavailabledrivers error
""")
# Request methods that read one input by name -> where it is, when that is known.
REQUEST_INPUT = {
    "query": "query", "post": "form", "header": "header", "cookie": "cookie",
    **dict.fromkeys(("input", "get", "string", "str", "integer", "float", "boolean", "date", "enum", "json",
                     "collect"), None),
}
REQUEST_INERT = _words("""
    input get query post header headers cookie cookies string str integer float boolean date enum json collect all only
    except validate validated validatewithbag safe has hasany filled isnotfilled anyfilled missing whenhas whenfilled
    merge mergeifmissing replace route session user ip ips useragent url fullurl fullurlwithquery path is routeis
    method getmethod ismethod ismethodsafe secure ajax pjax expectsjson wantsjson accepts bearertoken hasheader server
    file hasfile allfiles getcontent getclientip getpathinfo geturi getrequesturi gethost getschemeandhttphost getlocale
    setlocale hassession getsession old flash flashonly flashexcept segment segments toarray keys isxmlhttprequest
    getcontenttype getpreferredlanguage attributes hasvalidsignature host httphost
""")
STORAGE_WRITE = _words("""
    put putfile putfileas delete deletedirectory makedirectory move copy append prepend writestream setvisibility
    replace deletedirectories cleandirectory copydirectory movedirectory ensuredirectoryexists chmod link
""")
STORAGE_READ = _words("""
    get json exists missing size lastmodified files allfiles directories alldirectories url temporaryurl path download
    response readstream mimetype getvisibility checksum isfile isdirectory extension basename name dirname hash glob
    isreadable iswritable type lines
""")
AUTH_WRITE = _words("""
    login loginusingid logout logoutotherdevices logoutcurrentdevice attempt attemptwhen once onceusingid
    setuser forgetuser
""")
CONTROLLER_INERT = _words("""
    middleware validate validatewithbag authorize authorizeforuser authorizeresource callaction getmiddleware
    json render renderview renderform renderblock redirect redirecttoroute generateurl createform createformbuilder
    createnotfoundexception createaccessdeniedexception addflash isgranted denyaccessunlessgranted getparameter
    file stream iscsrftokenvalid
""")
COMMAND_INERT = _words("""
    info error warn line comment question alert ask askwithcompletion confirm anticipate choice secret table newline
    argument arguments option options hasargument hasoption withprogressbar getoutput fail setdescription components
""")

# -- PHP's own functions -----------------------------------------------------------

FILE_WRITE_FUNCTIONS = _words("""
    file_put_contents move_uploaded_file unlink copy rename mkdir rmdir touch chmod chown chgrp symlink link tempnam
    tmpfile ftruncate
""")

# Functions that run another program.
PROCESS_FUNCTIONS = _words("exec passthru pcntl_exec popen proc_open shell_exec system")

# Functions that run one of their arguments -> its position.
CALLBACK_ARG = {
    "array_map": 0, "call_user_func": 0, "call_user_func_array": 0, "register_shutdown_function": 0,
    "set_error_handler": 0, "set_exception_handler": 0, "spl_autoload_register": 0, "forward_static_call": 0,
    "forward_static_call_array": 0, "header_register_callback": 0,
    "array_walk": 1, "array_walk_recursive": 1, "array_reduce": 1, "usort": 1, "uasort": 1, "uksort": 1,
    "preg_replace_callback": 1, "iterator_apply": 1, "array_filter": 1, "ob_start": 0,
    "array_udiff": -1, "array_uintersect": -1, "array_diff_ukey": -1, "array_intersect_ukey": -1,
}

INERT_FUNCTIONS = _words("""
    isset empty unset exit die list array
    abs acos acosh array_change_key_case array_chunk array_column array_combine array_count_values array_diff
    array_diff_assoc array_diff_key array_fill array_fill_keys array_flip array_intersect array_intersect_assoc
    array_intersect_key array_is_list array_key_exists array_key_first array_key_last array_keys array_merge
    array_merge_recursive array_multisort array_pad array_pop array_product array_push array_rand array_replace
    array_replace_recursive array_reverse array_search array_shift array_slice array_splice array_sum array_unique
    array_unshift array_values arsort asin asinh asort atan atan2 atanh base64_decode base64_encode base_convert
    basename bin2hex bindec boolval bcadd bccomp bcdiv bcmod bcmul bcpow bcscale bcsqrt bcsub
    ceil checkdate chr chunk_split class_exists class_implements clearstatcache closedir compact connection_status
    constant cos cosh count crc32 ctype_alnum ctype_alpha ctype_cntrl ctype_digit ctype_graph
    ctype_lower ctype_print ctype_punct ctype_space ctype_upper ctype_xdigit current
    date date_add date_create date_create_immutable date_default_timezone_get date_default_timezone_set date_diff
    date_format date_interval_format date_modify date_parse date_parse_from_format date_sub date_timestamp_get debug_backtrace
    debug_print_backtrace decbin dechex decoct define defined deg2rad dirname disk_free_space disk_total_space
    each end enum_exists error_clear_last error_get_last error_log error_reporting escapeshellarg escapeshellcmd exp explode extension_loaded
    extract fclose fdiv feof fflush fgetc fgetcsv fgets file_exists fileatime filectime filemtime fileperms filesize
    filetype filter_has_var filter_input_array filter_var filter_var_array finfo_close finfo_file finfo_open floatval
    flock floor flush fmod fnmatch fpassthru fread fscanf fseek fstat ftell func_get_arg func_get_args
    func_num_args function_exists gc_collect_cycles get_called_class get_class get_class_methods get_class_vars get_debug_type
    get_object_vars get_parent_class get_resource_type getallheaders getcwd getdate getenv gethostname getimagesize
    getimagesizefromstring getmypid getrandmax gettype glob gmdate gmmktime gzcompress gzdecode gzdeflate gzencode gzinflate
    gzuncompress hash hash_algos hash_equals hash_file hash_hmac header header_remove headers_list headers_sent hex2bin
    hexdec highlight_string hrtime html_entity_decode htmlentities htmlspecialchars htmlspecialchars_decode
    http_build_query http_response_code hypot iconv iconv_strlen iconv_substr idate ignore_user_abort implode in_array
    ini_get ini_set intdiv interface_exists intval ip2long is_a is_array is_bool is_callable is_countable is_dir
    is_double is_executable is_file is_finite is_float is_infinite is_int is_integer is_iterable is_link is_long
    is_nan is_null is_numeric is_object is_readable is_resource is_scalar is_string is_subclass_of is_uploaded_file
    is_writable is_writeable iterator_count iterator_to_array join json_decode json_encode json_last_error json_last_error_msg
    key krsort ksort lcfirst lcg_value levenshtein libxml_clear_errors libxml_get_errors libxml_use_internal_errors
    localeconv localtime log log10 log1p log2 long2ip ltrim max mb_check_encoding mb_convert_case mb_convert_encoding
    mb_detect_encoding mb_internal_encoding mb_language mb_str_pad mb_str_split mb_strimwidth mb_stripos mb_strlen
    mb_strpos mb_strrpos mb_strstr mb_strtolower mb_strtoupper mb_strwidth mb_substitute_character mb_substr mb_substr_count
    md5 md5_file memory_get_peak_usage memory_get_usage metaphone method_exists mhash microtime mime_content_type
    min mktime money_format mt_getrandmax mt_rand mt_srand natcasesort natsort next nl2br number_format
    ob_clean ob_end_clean ob_end_flush ob_flush ob_get_clean ob_get_contents ob_get_flush ob_get_length ob_get_level
    ob_implicit_flush octdec opendir openssl_cipher_iv_length openssl_decrypt openssl_encrypt openssl_random_pseudo_bytes
    openssl_verify ord pack pclose parse_ini_file parse_ini_string parse_str parse_url password_get_info password_needs_rehash
    pathinfo php_sapi_name php_uname phpinfo phpversion pi pos pow preg_grep preg_last_error preg_last_error_msg
    preg_match preg_match_all preg_quote preg_replace preg_split prev print_r printf proc_close proc_get_status property_exists quoted_printable_decode
    quoted_printable_encode rad2deg rand random_bytes random_int range rawurldecode rawurlencode readdir realpath reset
    restore_error_handler restore_exception_handler rewind rewinddir round rsort rtrim scandir session_abort session_cache_limiter
    session_destroy session_get_cookie_params session_id session_name session_set_cookie_params session_start session_status
    session_unset session_write_close set_time_limit setcookie setlocale setrawcookie settype sha1 sha1_file shuffle
    similar_text simplexml_load_string sin sinh sizeof sleep sort soundex sprintf sqrt srand sscanf str_contains
    str_ends_with str_getcsv str_ireplace str_pad str_repeat str_replace str_rot13 str_split str_starts_with
    str_word_count strcasecmp strchr strcmp strcoll strcspn stream_context_create stream_get_contents strftime strip_tags
    stripos stripslashes stristr strlen strnatcasecmp strnatcmp strncasecmp strncmp strpbrk strpos strrchr strrev
    strripos strrpos strspn strstr strtok strtolower strtotime strtoupper strtr strval substr substr_compare substr_count
    substr_replace sys_get_temp_dir tan tanh time timezone_identifiers_list timezone_open trait_exists trigger_error trim
    ucfirst ucwords uniqid unpack urldecode urlencode usleep utf8_decode utf8_encode var_dump var_export
    version_compare vprintf vsprintf wordwrap addslashes addcslashes stripcslashes nl_langinfo lstat stat
    curl_init curl_setopt curl_setopt_array curl_close curl_error curl_errno curl_getinfo curl_strerror curl_version
    curl_multi_init curl_multi_add_handle curl_multi_remove_handle curl_multi_close curl_multi_select
    curl_multi_getcontent curl_multi_info_read curl_reset
    mysqli_connect mysqli_init mysqli_real_connect mysqli_close mysqli_connect_errno mysqli_connect_error mysqli_errno
    mysqli_error mysqli_fetch_all mysqli_fetch_array mysqli_fetch_assoc mysqli_fetch_field mysqli_fetch_fields
    mysqli_fetch_object mysqli_fetch_row mysqli_fetch_column mysqli_free_result mysqli_insert_id mysqli_num_fields
    mysqli_num_rows mysqli_affected_rows mysqli_real_escape_string mysqli_escape_string mysqli_select_db
    mysqli_set_charset mysqli_report mysqli_options mysqli_ssl_set mysqli_begin_transaction mysqli_rollback
    mysqli_autocommit mysqli_stmt_bind_param mysqli_stmt_bind_result mysqli_stmt_close mysqli_stmt_error
    mysqli_stmt_fetch mysqli_stmt_get_result mysqli_stmt_num_rows mysqli_stmt_store_result mysqli_data_seek
    mysqli_more_results mysqli_next_result mysqli_store_result mysqli_ping
    mysql_connect mysql_pconnect mysql_close mysql_select_db mysql_error mysql_errno mysql_fetch_array
    mysql_fetch_assoc mysql_fetch_object mysql_fetch_row mysql_free_result mysql_insert_id mysql_num_rows
    mysql_num_fields mysql_affected_rows mysql_real_escape_string mysql_escape_string mysql_result mysql_data_seek
    mysql_set_charset
""")
