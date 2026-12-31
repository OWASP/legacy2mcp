# Connector catalog

legacy2mcp's goal is `legacy2mcp init <anything>`: any system becomes a safe, typed, audit-logged MCP server. This page lists the systems we know about, what's supported today, what has an issue, and hundreds of open ideas. Pick any open idea and propose it: you don't need to wait for an issue to exist.

**Status:** ✅ supported today · 🧩 has an issue (click to claim it) · 💡 open idea

## How to propose a connector

1. Pick a 💡 line below, or any system not listed that fits the rules.
2. Comment on [#644](https://github.com/OWASP/legacy2mcp/issues/644) with the system's name, what an agent would do with it, and how you'd test it (a free sandbox, a public sample, or a fake server).
3. A maintainer opens a full issue with a design sketch and assigns it to you. One open claim per person (a second once your PR is green and waiting on review), and a design note before code, as always.

## What's in scope, and what isn't

Every connector keeps legacy2mcp's safety model: **read-only by default, an explicit allowlist, every call audit-logged, secrets as env var names, bounded output.**

**In scope:** official APIs, documented protocols, and files you own or are allowed to read.

**Out of scope, and we won't open issues for:**
- scraping sites or apps against their terms, and unofficial or reverse-engineered APIs
- bypassing authentication, paywalls, rate limits or licensing
- collecting data about other people without their consent (tracking, people-search, surveillance)
- offensive security tooling
- anything that moves money, places trades, or controls vehicles, machines or industrial equipment without the confirmation and limits in #589. Industrial protocols (Modbus, BACnet, PLCs) are read-only, full stop.
- real personal, patient or customer data in issues, PRs or tests: use synthetic or sandbox data


## Files and formats

| System | How it would connect | Status |
|---|---|---|
| Excel (.xlsx, .xlsm) and CSV/TSV | spreadsheet adapter | ✅ |
| PDF | pdf adapter | ✅ |
| HAR, OpenAPI, Postman, WSDL files | init detects them | ✅ |
| EDI X12 and EDIFACT files | edi adapter | ✅ |
| HL7 v2 files | hl7 adapter | ✅ |
| SWIFT MT messages | swift_mt adapter | ✅ |
| ISO 8583 captures | iso8583 adapter | ✅ |
| Word, Markdown and text folders | documents adapter | 🧩 [#520](https://github.com/OWASP/legacy2mcp/issues/520) |
| Jupyter notebooks (.ipynb) | new adapter, never executed | 🧩 [#583](https://github.com/OWASP/legacy2mcp/issues/583) |
| Parquet, Arrow and Feather | new adapter (pyarrow) | 🧩 [#584](https://github.com/OWASP/legacy2mcp/issues/584) |
| JSON Lines, NDJSON and JSON arrays | new adapter | 🧩 [#585](https://github.com/OWASP/legacy2mcp/issues/585) |
| COBOL copybook + EBCDIC data files | new adapter | 🧩 [#586](https://github.com/OWASP/legacy2mcp/issues/586) |
| Photoshop .psd / .psb | new adapter (psd-tools), no rendering | 🧩 [#632](https://github.com/OWASP/legacy2mcp/issues/632) |
| Apple Health export.zip | new adapter | 🧩 [#594](https://github.com/OWASP/legacy2mcp/issues/594) |
| XML files with an XSD | new adapter: XSD gives the schema | 💡 |
| YAML / TOML / INI config folders | new adapter, secrets redacted | 💡 |
| OpenDocument (.ods, .odt) | spreadsheet / documents adapters | 💡 |
| Excel binary (.xlsb) and Apple Numbers | spreadsheet adapter extension | 💡 |
| RTF and EPUB | documents adapter extension | 💡 |
| Outlook .msg and .eml files | new file adapter | 💡 |
| .mbox mail archives | new file adapter (offline twin of IMAP) | 💡 |
| .ics calendar files | new file adapter | 💡 |
| .vcf contact files | new file adapter | 💡 |
| GeoJSON, KML, GPX | new file adapter | 💡 |
| Shapefiles and GeoPackage | new file adapter | 💡 |
| NetCDF and HDF5 (science data) | new file adapter | 💡 |
| FITS (astronomy) | new file adapter | 💡 |
| Avro and ORC files | Parquet adapter extension | 💡 |
| SAS, SPSS and Stata files | new file adapter (pyreadstat) | 💡 |
| R .rds and MATLAB .mat files | new file adapter | 💡 |
| DXF CAD drawings | new file adapter (ezdxf): layers, blocks, text | 💡 |
| IFC building models (BIM) | new file adapter: elements and properties | 💡 |
| Image EXIF / IPTC metadata | new file adapter, no pixels | 💡 |
| Audio and video metadata | new file adapter (tags, duration, codecs) | 💡 |
| ZIP and TAR archive listings | new file adapter, listing only | 💡 |
| Fixed-width text reports | new adapter with a declared layout | 💡 |
| dBase / FoxPro .dbf | new file adapter | 💡 |
| Log files (nginx, Apache, syslog) | new file adapter, secrets redacted | 💡 |
| Local git repository history | new adapter: commits, blame, files at a revision | 💡 |
| Microsoft Project .mpp | new file adapter | 💡 |
| Google Takeout exports | file adapters by format | 💡 |
| Android Health Connect exports | new file adapter | 💡 |
| GTFS transit feeds (static zip) | new file adapter | 💡 |

## Databases and warehouses

| System | How it would connect | Status |
|---|---|---|
| PostgreSQL, MySQL/MariaDB, SQL Server, Oracle, SQLite | db adapter | ✅ |
| Db2, Teradata, Firebird, SQL Anywhere, Progress OpenEdge | db adapter | ✅ |
| SAP ASE (Sybase), Informix, Microsoft Access | db adapter | ✅ |
| Snowflake | db adapter | ✅ |
| MongoDB, Cassandra/ScyllaDB, Redis, Elasticsearch/OpenSearch | their adapters | ✅ |
| Google BigQuery | db dialect with a cost cap | 🧩 [#634](https://github.com/OWASP/legacy2mcp/issues/634) |
| dbt projects | init writes a db config from manifest.json | 🧩 [#588](https://github.com/OWASP/legacy2mcp/issues/588) |
| Amazon Redshift | db dialect (Postgres wire) | 💡 |
| Azure Synapse / Fabric warehouse | db dialect (SQL Server wire) | 💡 |
| Databricks SQL | db dialect | 💡 |
| ClickHouse | db dialect | 💡 |
| DuckDB files | db dialect | 💡 |
| Trino / Presto / Starburst | db dialect | 💡 |
| Apache Hive / Spark Thrift server | db dialect | 💡 |
| SAP HANA | db dialect | 💡 |
| Vertica, Exasol, Greenplum | db dialects | 💡 |
| CockroachDB, YugabyteDB, TimescaleDB | db adapter (Postgres wire), test and document | 💡 |
| SingleStore, TiDB, Vitess | db adapter (MySQL wire), test and document | 💡 |
| Actian Ingres / Zen (Btrieve) | db dialect over ODBC | 💡 |
| InterSystems IRIS / Caché (MUMPS) | db dialect or new adapter | 💡 |
| UniData / UniVerse (Pick, MultiValue) | new adapter | 💡 |
| Software AG Adabas | new adapter | 💡 |
| CA IDMS | new adapter | 💡 |
| Paradox and FileMaker | ODBC dialect / FileMaker Data API guide | 💡 |
| Neo4j | new adapter: allowlisted Cypher queries | 💡 |
| Amazon DynamoDB | new adapter: allowlisted tables and key queries | 💡 |
| Azure Cosmos DB | new adapter | 💡 |
| Couchbase and CouchDB | new adapters | 💡 |
| Firebase Firestore | new adapter | 💡 |
| InfluxDB | new adapter: allowlisted queries | 💡 |
| Prometheus | new adapter: allowlisted PromQL | 💡 |
| Apache Druid and Pinot | new adapters | 💡 |
| HBase | new adapter | 💡 |
| Solr, Meilisearch, Typesense | new search adapters (fixed query shape) | 💡 |
| etcd, Consul KV, ZooKeeper | new adapters, read-only keys | 💡 |
| Chroma | vector search adapter | 🧩 [#582](https://github.com/OWASP/legacy2mcp/issues/582) |
| pgvector, Qdrant, LanceDB, Weaviate, Milvus | vector search follow-ups to #582 | 💡 |

## APIs and protocols

| System | How it would connect | Status |
|---|---|---|
| SOAP / WSDL (WS-Security, mTLS) | soap adapter | ✅ |
| REST / OpenAPI / Swagger / Postman | rest adapter | ✅ |
| GraphQL | graphql adapter | ✅ |
| gRPC (reflection or protos) | grpc adapter | ✅ |
| Java RMI, CORBA, ONC RPC | their adapters | ✅ |
| SAP RFC / BAPI | sap_rfc adapter | ✅ |
| LDAP / Active Directory | ldap adapter | ✅ |
| OPC UA | opcua adapter | ✅ |
| MQTT, JMS, RabbitMQ, IBM MQ, Kafka, SQS, MSMQ | queue, jms and mqtt adapters | ✅ |
| SFTP / FTP drop folders | file_drop adapter | ✅ |
| IMAP mail | email adapter | ✅ |
| IBM IMS Connect, TN3270 screens | ims and tn3270 adapters | ✅ |
| OData CSDL / $metadata | native discovery | 🧩 [#396](https://github.com/OWASP/legacy2mcp/issues/396) |
| IBM i programs (XMLSERVICE) | ibmi adapter | ✅ |
| IBM CICS (CTG ECI) | new adapter | 🧩 [#105](https://github.com/OWASP/legacy2mcp/issues/105) |
| TN5250 (IBM i screens) | new adapter | 🧩 [#123](https://github.com/OWASP/legacy2mcp/issues/123) |
| VT100 / SSH terminal apps | new adapter | 🧩 [#124](https://github.com/OWASP/legacy2mcp/issues/124) |
| JSON-RPC 2.0 | new adapter | 💡 |
| XML-RPC | new adapter | 💡 |
| Apache Thrift | new adapter | 💡 |
| AsyncAPI specs | discovery for queue/MQTT tools | 💡 |
| WebSocket and Server-Sent Events streams | new adapter: latest message, read-only | 💡 |
| SNMP | new adapter: GET/WALK only, never SET | 💡 |
| NETCONF / RESTCONF (YANG) | new adapter: get-config only | 💡 |
| Redfish / IPMI (server hardware) | new adapter: sensors and inventory, read-only | 💡 |
| Windows COM objects (VB6 and ActiveX DLLs) | com adapter | ✅ |
| WMI (Windows management) | new adapter: allowlisted classes | 💡 |
| WebDAV, CalDAV, CardDAV | new adapters | 💡 |
| POP3 | email adapter extension | 💡 |
| AS2 / OFTP2 (EDI transport) | new adapter: received messages, read-only | 💡 |
| NATS, Apache Pulsar | queue adapter extensions | 💡 |
| Amazon Kinesis, Azure Service Bus, Google Pub/Sub | queue adapter extensions | 💡 |
| TIBCO Rendezvous | new adapter | 💡 |
| CoAP and LwM2M (IoT) | new adapters | 💡 |
| Modbus TCP | new adapter: read registers only, never write | 💡 |
| BACnet (building automation) | new adapter: read properties only | 💡 |
| KNX (building automation) | new adapter: read only | 💡 |
| MTConnect (CNC machines) | new adapter (XML over HTTP) | 💡 |
| DDS | see the ROS 2 adapter (#591) | 💡 |

## Enterprise applications

| System | How it would connect | Status |
|---|---|---|
| Salesforce | soap and rest adapters | ✅ |
| Microsoft Dynamics 365 / CRM / NAV / AX | rest and soap adapters, guides | ✅ |
| SAP OData services | rest adapter, guide | ✅ |
| z/OS Connect (CICS and IMS) | rest adapter, guide | ✅ |
| MuleSoft APIs | rest adapter, guide | ✅ |
| Pega | guide | 🧩 [#603](https://github.com/OWASP/legacy2mcp/issues/603) |
| ServiceNow | guide | 🧩 [#604](https://github.com/OWASP/legacy2mcp/issues/604) |
| Workday | guide (SOAP) | 🧩 [#605](https://github.com/OWASP/legacy2mcp/issues/605) |
| Oracle NetSuite | guide (SOAP and REST) | 🧩 [#606](https://github.com/OWASP/legacy2mcp/issues/606) |
| HubSpot | guide | 🧩 [#607](https://github.com/OWASP/legacy2mcp/issues/607) |
| Zendesk | guide | 🧩 [#608](https://github.com/OWASP/legacy2mcp/issues/608) |
| IBM Maximo | guide | 🧩 [#609](https://github.com/OWASP/legacy2mcp/issues/609) |
| Adobe Experience Manager | guide | 🧩 [#633](https://github.com/OWASP/legacy2mcp/issues/633) |
| Power BI | new adapter: allowlisted DAX | 🧩 [#639](https://github.com/OWASP/legacy2mcp/issues/639) |
| Azure DevOps / TFS | guide | 🧩 [#640](https://github.com/OWASP/legacy2mcp/issues/640) |
| Oracle E-Business Suite | guide | 🧩 [#133](https://github.com/OWASP/legacy2mcp/issues/133) |
| PeopleSoft | guide | 🧩 [#134](https://github.com/OWASP/legacy2mcp/issues/134) |
| JD Edwards | guide | 🧩 [#135](https://github.com/OWASP/legacy2mcp/issues/135) |
| Siebel | guide | 🧩 [#136](https://github.com/OWASP/legacy2mcp/issues/136) |
| TIBCO BusinessWorks | guide | 🧩 [#137](https://github.com/OWASP/legacy2mcp/issues/137) |
| webMethods Integration Server | guide | 🧩 [#138](https://github.com/OWASP/legacy2mcp/issues/138) |
| BizTalk Server | guide | 🧩 [#140](https://github.com/OWASP/legacy2mcp/issues/140) |
| HCL (Lotus) Notes / Domino | new adapter | 🧩 [#102](https://github.com/OWASP/legacy2mcp/issues/102) |
| Progress OpenEdge PASOE | guide | 🧩 [#129](https://github.com/OWASP/legacy2mcp/issues/129) |
| SAP S/4HANA and SuccessFactors (OData) | guide | 💡 |
| SAP Ariba and Concur | guides | 💡 |
| SAP PI/PO and Cloud Integration | guide | 💡 |
| Oracle Fusion Cloud (REST) | guide | 💡 |
| Oracle SOA Suite / Service Bus | guide | 💡 |
| Infor M3, LN and CloudSuite (ION API) | guide | 💡 |
| Epicor | guide (REST/OData) | 💡 |
| Sage X3 and Intacct | guides | 💡 |
| QuickBooks Online | guide | 💡 |
| Xero | guide | 💡 |
| Odoo | guide (XML-RPC / JSON-RPC) | 💡 |
| ERPNext | guide | 💡 |
| Zoho CRM and Books | guides | 💡 |
| SugarCRM | guide | 💡 |
| Pipedrive | guide | 💡 |
| Freshdesk and Freshservice | guides | 💡 |
| Jira (Cloud and Data Center) | guide or adapter (JQL from a fixed shape) | 💡 |
| BMC Remedy / Helix | guide | 💡 |
| Ivanti and Cherwell service management | guides | 💡 |
| ManageEngine ServiceDesk Plus | guide | 💡 |
| Infor EAM | guide | 💡 |
| UKG / Kronos | guide | 💡 |
| ADP | guide | 💡 |
| BambooHR | guide | 💡 |
| Greenhouse and Lever (recruiting) | guides | 💡 |
| Coupa | guide | 💡 |
| Appian, OutSystems, Mendix | guides | 💡 |
| Camunda and IBM BPM | guides | 💡 |
| Boomi, Informatica, Talend | guides | 💡 |
| IBM App Connect / Integration Bus | guide | 💡 |
| WSO2 API Manager | guide | 💡 |
| Apigee, Kong, Azure API Management | import their API catalogs as OpenAPI | 💡 |
| Tableau | guide (REST and Metadata API) | 💡 |
| Qlik Sense | guide | 💡 |
| MicroStrategy, Cognos, BusinessObjects | guides | 💡 |
| SQL Server Reporting Services | guide | 💡 |
| Looker, Metabase, Superset | guides | 💡 |
| Grafana | guide: dashboards and alerts, read-only | 💡 |
| Splunk | new adapter: allowlisted saved searches | 💡 |
| Datadog, New Relic, Dynatrace | guides | 💡 |
| PagerDuty and Opsgenie | guides | 💡 |
| Jenkins | guide | 💡 |
| GitLab (self-managed) and Bitbucket Server | guides | 💡 |
| Gerrit | guide | 💡 |
| SonarQube | guide | 💡 |
| Artifactory and Nexus | guides | 💡 |
| TeamCity, Bamboo, Octopus Deploy | guides | 💡 |
| Ansible AWX / Tower | guide (job history, read-only) | 💡 |

## Productivity and collaboration

| System | How it would connect | Status |
|---|---|---|
| Google Sheets | google_sheets adapter | ✅ |
| Microsoft 365 (Outlook, OneDrive, SharePoint, Teams) | Microsoft Graph adapter | 🧩 [#597](https://github.com/OWASP/legacy2mcp/issues/597) |
| Gmail | guide (IMAP adapter) | 🧩 [#598](https://github.com/OWASP/legacy2mcp/issues/598) |
| Google Drive | new adapter | 🧩 [#630](https://github.com/OWASP/legacy2mcp/issues/630) |
| Google Calendar | new adapter | 🧩 [#635](https://github.com/OWASP/legacy2mcp/issues/635) |
| Notion | new adapter | 🧩 [#628](https://github.com/OWASP/legacy2mcp/issues/628) |
| Confluence | new adapter | 🧩 [#629](https://github.com/OWASP/legacy2mcp/issues/629) |
| Amazon S3 and compatible stores | new adapter | 🧩 [#631](https://github.com/OWASP/legacy2mcp/issues/631) |
| Dropbox and Box | new adapters | 💡 |
| OneNote | Graph adapter follow-up (#597) | 💡 |
| Slack | guide or adapter (channels you allowlist) | 💡 |
| Mattermost, Rocket.Chat, Zulip | adapters or guides | 💡 |
| Discord | bot API, channels you administer | 💡 |
| Telegram | bot API, chats the bot is in | 💡 |
| Trello, Asana, Monday.com, ClickUp | guides | 💡 |
| Airtable and Smartsheet | adapters or guides | 💡 |
| Coda | guide | 💡 |
| Miro | guide (boards, read-only) | 💡 |
| Basecamp and Todoist | guides | 💡 |
| Evernote | guide | 💡 |
| Obsidian and Logseq vaults | documents adapter (#520) on the vault folder | 💡 |
| Zotero libraries | guide (web API) or SQLite file | 💡 |
| Calibre libraries | db adapter on metadata.db | 💡 |
| WordPress | guide (REST API) | 💡 |
| Drupal (JSON:API) and Joomla | guides | 💡 |
| Contentful, Sanity, Strapi, Ghost | guides | 💡 |
| RSS and Atom feeds | new adapter (good first) | 💡 |
| Discourse forums | guide | 💡 |

## Social and media (official APIs only)

| System | How it would connect | Status |
|---|---|---|
| Bluesky | new adapter | 🧩 [#599](https://github.com/OWASP/legacy2mcp/issues/599) |
| Mastodon / fediverse | new adapter | 🧩 [#600](https://github.com/OWASP/legacy2mcp/issues/600) |
| X (Twitter) | guide, official API v2 | 🧩 [#601](https://github.com/OWASP/legacy2mcp/issues/601) |
| LinkedIn company pages | guide, official API | 🧩 [#602](https://github.com/OWASP/legacy2mcp/issues/602) |
| Facebook Pages and Instagram insights | guide, official Graph API | 🧩 [#641](https://github.com/OWASP/legacy2mcp/issues/641) |
| Meta ads insights | guide, read-only | 🧩 [#642](https://github.com/OWASP/legacy2mcp/issues/642) |
| YouTube | guide | 🧩 [#638](https://github.com/OWASP/legacy2mcp/issues/638) |
| Reddit | guide, official API | 💡 |
| Threads | guide, official API | 💡 |
| Pinterest | guide, official API | 💡 |
| TikTok | guide, official Display / Research API | 💡 |
| Twitch | guide | 💡 |
| Hacker News | guide (official Firebase API) | 💡 |
| Stack Exchange | guide | 💡 |
| Lemmy | guide | 💡 |
| Spotify | guide: your own library and playlists | 💡 |
| Last.fm and MusicBrainz | guides | 💡 |
| Podcasts (RSS) | RSS adapter | 💡 |
| Plex and Jellyfin | guides (your own server) | 💡 |
| Figma | guide (REST, read-only) | 💡 |
| Cloudinary and Bynder (DAM) | guides | 💡 |

## AI and data science

| System | How it would connect | Status |
|---|---|---|
| LLM prompt templates as tools | llm adapter | 🧩 [#522](https://github.com/OWASP/legacy2mcp/issues/522) |
| LLM provider recipes (Grok, NVIDIA NIM, Hugging Face, Ollama, vLLM) | guide | 🧩 [#614](https://github.com/OWASP/legacy2mcp/issues/614) |
| ONNX models | new adapter | 🧩 [#581](https://github.com/OWASP/legacy2mcp/issues/581) |
| NVIDIA Triton / KServe v2 | new adapter | 🧩 [#612](https://github.com/OWASP/legacy2mcp/issues/612) |
| Hugging Face datasets | new adapter | 🧩 [#613](https://github.com/OWASP/legacy2mcp/issues/613) |
| Agent eval harness | legacy2mcp eval | 🧩 [#587](https://github.com/OWASP/legacy2mcp/issues/587) |
| MLflow tracking and model registry | guide or adapter | 💡 |
| Weights & Biases | guide | 💡 |
| Amazon SageMaker, Vertex AI, Azure ML endpoints | guides (invoke as a typed tool) | 💡 |
| Kaggle datasets | adapter or guide | 💡 |
| TensorBoard logs | new file adapter | 💡 |
| Label Studio | guide | 💡 |
| Airflow | guide: DAG and run status, read-only | 💡 |
| Prefect and Dagster | guides | 💡 |
| Great Expectations / Soda results | guides | 💡 |
| Feast feature store | guide | 💡 |
| Pinecone | vector search follow-up to #582 | 💡 |

## Healthcare (synthetic data only)

| System | How it would connect | Status |
|---|---|---|
| FHIR servers | rest adapter, discovery, guide | ✅ |
| HL7 v2 | hl7 adapter | ✅ |
| DICOMweb (PACS) | new adapter, no pixel data | 🧩 [#616](https://github.com/OWASP/legacy2mcp/issues/616) |
| HIPAA X12 837/835/270/271 | edi adapter extension | 🧩 [#617](https://github.com/OWASP/legacy2mcp/issues/617) |
| Epic and Oracle Health (Cerner) sandboxes | guide | 🧩 [#618](https://github.com/OWASP/legacy2mcp/issues/618) |
| CMS Blue Button 2.0 | guide | 🧩 [#619](https://github.com/OWASP/legacy2mcp/issues/619) |
| openFDA | guide | 🧩 [#620](https://github.com/OWASP/legacy2mcp/issues/620) |
| ClinicalTrials.gov | guide | 🧩 [#621](https://github.com/OWASP/legacy2mcp/issues/621) |
| ICD-10, LOINC, RxNorm lookups | guide | 🧩 [#622](https://github.com/OWASP/legacy2mcp/issues/622) |
| VistA (VA, MUMPS RPC broker) | new adapter | 💡 |
| OpenEMR and OpenMRS | guides | 💡 |
| Orthanc | DICOMweb adapter (#616) | 💡 |
| athenahealth | guide | 💡 |
| CDA documents | new file adapter | 💡 |
| IHE XDS registries | new adapter | 💡 |
| Dexcom (CGM, official sandbox) | guide or adapter | 💡 |
| PubMed / Entrez | guide | 💡 |

## Insurance and finance

| System | How it would connect | Status |
|---|---|---|
| SWIFT MT and ISO 8583 | their adapters | ✅ |
| Guidewire | guide | 🧩 [#610](https://github.com/OWASP/legacy2mcp/issues/610) |
| Duck Creek | guide | 🧩 [#623](https://github.com/OWASP/legacy2mcp/issues/623) |
| Vertafore AMS360 | guide | 🧩 [#624](https://github.com/OWASP/legacy2mcp/issues/624) |
| Robinhood Crypto (official API, read-only) | new adapter | 🧩 [#615](https://github.com/OWASP/legacy2mcp/issues/615) |
| Applied Epic | guide | 💡 |
| Majesco, Sapiens, Insurity | guides | 💡 |
| ISO 20022 MX files (pacs, camt) | new file adapter | 💡 |
| FIX protocol messages and logs | new file adapter, read-only | 💡 |
| BAI2 bank statement files | new file adapter | 💡 |
| NACHA ACH files | new file adapter | 💡 |
| OFX / QFX statements | new file adapter | 💡 |
| Plaid | guide, official API | 💡 |
| Open Banking (UK, Berlin Group sandboxes) | guides | 💡 |
| Stripe | guide, restricted read-only key | 💡 |
| PayPal reporting, Square, Adyen reports | guides | 💡 |
| Alpaca (paper trading, read-only) | new adapter | 💡 |
| Interactive Brokers Client Portal | guide, read-only | 💡 |
| Coinbase | guide, official API, read-only | 💡 |
| SEC EDGAR filings | guide (free, good first) | 💡 |
| XBRL financial filings | new file adapter | 💡 |
| FRED economic data | guide (free, good first) | 💡 |
| World Bank, IMF, ECB data | guides (free) | 💡 |

## Government and public data

| System | How it would connect | Status |
|---|---|---|
| data.gov and other CKAN portals | guide | 💡 |
| EU and national open data portals | guides | 💡 |
| US Census API | guide | 💡 |
| NOAA and other weather services | guides | 💡 |
| OpenStreetMap (Overpass, allowlisted queries) | guide | 💡 |
| USGS earthquakes and water data | guides | 💡 |
| NASA open APIs | guide | 💡 |
| Eurostat and UK ONS | guides | 💡 |
| UK Companies House | guide | 💡 |
| Patents (USPTO, EPO OPS) | guides | 💡 |
| arXiv, Crossref, OpenAlex | guides | 💡 |
| Wikidata (allowlisted SPARQL) and Wikipedia | guides | 💡 |

## Industry, retail and logistics

| System | How it would connect | Status |
|---|---|---|
| AVEVA PI System (PI Web API) | guide | 💡 |
| Ignition (Inductive Automation) | guide | 💡 |
| Siemens S7 and Allen-Bradley PLCs | new adapters, read-only tags, never write | 💡 |
| Plant historians | guides | 💡 |
| Shopify | guide, read scopes only | 💡 |
| WooCommerce, Adobe Commerce (Magento), BigCommerce | guides | 💡 |
| Amazon Selling Partner API | guide | 💡 |
| eBay and Etsy | guides | 💡 |
| Lightspeed and other POS systems | guides | 💡 |
| FedEx, UPS, USPS, DHL tracking | guides | 💡 |
| OpenSky flight data | guide | 💡 |
| TM Forum Open APIs (telecom) | guide | 💡 |
| Twilio logs | guide | 💡 |
| Call detail record (CDR) files | spreadsheet / new file adapter | 💡 |
| Moodle, Canvas, Blackboard (LMS) | guides | 💡 |
| PowerSchool and Ellucian Banner (SIS) | guides | 💡 |

## Devices and the physical world (read-only first; actions wait for #589)

| System | How it would connect | Status |
|---|---|---|
| Physical-world safety layer | shared module | 🧩 [#589](https://github.com/OWASP/legacy2mcp/issues/589) |
| Home Assistant | new adapter | 🧩 [#590](https://github.com/OWASP/legacy2mcp/issues/590) |
| ROS 2 robots | new adapter | 🧩 [#591](https://github.com/OWASP/legacy2mcp/issues/591) |
| OBD-II (ELM327) | new adapter | 🧩 [#592](https://github.com/OWASP/legacy2mcp/issues/592) |
| Smartcar | new adapter | 🧩 [#593](https://github.com/OWASP/legacy2mcp/issues/593) |
| Roku TVs | new adapter | 🧩 [#595](https://github.com/OWASP/legacy2mcp/issues/595) |
| Zigbee and Z-Wave via Zigbee2MQTT | guide (mqtt adapter) | 🧩 [#596](https://github.com/OWASP/legacy2mcp/issues/596) |
| WHOOP | new adapter | 🧩 [#625](https://github.com/OWASP/legacy2mcp/issues/625) |
| Oura | new adapter | 🧩 [#626](https://github.com/OWASP/legacy2mcp/issues/626) |
| Tesla Fleet API | new adapter, never wakes the car | 🧩 [#643](https://github.com/OWASP/legacy2mcp/issues/643) |
| Matter | new adapter (python-matter-server) | 💡 |
| Philips Hue | new adapter (local API) | 💡 |
| SmartThings | guide | 💡 |
| Google Nest (Device Access) | guide | 💡 |
| ecobee | guide | 💡 |
| Enphase, SolarEdge, Fronius (solar) | guides or adapters | 💡 |
| Shelly, Tasmota, ESPHome | mqtt guide / local API adapters | 💡 |
| OctoPrint (3D printers) | guide | 💡 |
| Printers (IPP status) | new adapter | 💡 |
| UPS power status (NUT) | new adapter | 💡 |
| Synology NAS | guide | 💡 |
| Sonos | guide | 💡 |
| LG webOS and Samsung TVs | follow-ups to #595 | 💡 |
| Fitbit, Withings, Polar, Strava | guides or adapters | 💡 |
| Garmin | partner-only API, note in docs | 💡 |
| Netatmo and Ambient Weather stations | guides | 💡 |

---

351 lines: 35 supported, 74 with an issue, 242 open ideas. Many lines cover several products, so the real count of systems is higher. Missing something? Propose it on #644.
