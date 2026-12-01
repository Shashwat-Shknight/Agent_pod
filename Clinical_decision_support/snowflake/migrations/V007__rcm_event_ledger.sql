-- =====================================================================
-- V007: the RCM event ledger.
--
-- One row per revenue-cycle event (sent to RCM, scrubbed, submitted, 277CA,
-- 835 posted, underpayment found, corrected claim, appeal, write-off,
-- patient payment). Each event carries the hash of the previous event on
-- the same account, so any edit or deletion of history is detectable
-- (app.rcm.ledger.verify). EVENT_TEXT is the exact canonical JSON the hash
-- was computed over; EVENT_JSON is the same document for SQL.
-- Additive only: no existing table changes.
-- =====================================================================

CREATE TABLE IF NOT EXISTS BILLING.RCM_EVENTS (
    EVENT_ID       STRING        NOT NULL,
    ACCOUNT_ID     STRING        NOT NULL,
    SEQ            NUMBER(10)    NOT NULL,
    ENCOUNTER_ID   STRING,
    PATIENT_ID     STRING,
    EVENT_TYPE     STRING        NOT NULL,
    FROM_STATUS    STRING,
    TO_STATUS      STRING,
    ACTOR          STRING,
    OCCURRED_AT    TIMESTAMP_TZ  NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    EVENT_TEXT     STRING        NOT NULL,
    EVENT_JSON     VARIANT,
    PREV_HASH      STRING        NOT NULL,
    HASH           STRING        NOT NULL,
    RECORDED_AT    TIMESTAMP_TZ  NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    CONSTRAINT PK_RCM_EVENTS PRIMARY KEY (EVENT_ID),
    CONSTRAINT UQ_RCM_EVENTS_SEQ UNIQUE (ACCOUNT_ID, SEQ)
)
COMMENT = 'Append-only, hash-chained revenue-cycle event ledger (one chain per patient account).';

CREATE OR REPLACE VIEW BILLING.V_RCM_ACCOUNT_STATE
COMMENT = 'Latest ledger event per account: where every claim stands now'
AS
SELECT ACCOUNT_ID,
       ENCOUNTER_ID,
       PATIENT_ID,
       TO_STATUS                                   AS CLAIM_STATUS,
       EVENT_JSON:"to_denial"::STRING              AS DENIAL_STATUS,
       EVENT_TYPE                                  AS LAST_EVENT,
       ACTOR                                       AS LAST_ACTOR,
       OCCURRED_AT                                 AS LAST_EVENT_AT,
       SEQ                                         AS EVENT_COUNT
  FROM BILLING.RCM_EVENTS
QUALIFY ROW_NUMBER() OVER (PARTITION BY ACCOUNT_ID ORDER BY SEQ DESC) = 1;

CREATE OR REPLACE VIEW BILLING.V_RCM_REMITTANCES
COMMENT = 'Posted 835s: payer, payments, patient share, denials and the simulation mode'
AS
SELECT ACCOUNT_ID,
       ENCOUNTER_ID,
       OCCURRED_AT                                   AS POSTED_AT,
       TO_STATUS                                     AS CLAIM_STATUS,
       EVENT_JSON:"payload":"payer"::STRING          AS PAYER,
       EVENT_JSON:"payload":"trace"::STRING          AS EFT_TRACE,
       EVENT_JSON:"payload":"charge"::NUMBER(14,2)   AS CHARGE,
       EVENT_JSON:"payload":"allowed"::NUMBER(14,2)  AS ALLOWED,
       EVENT_JSON:"payload":"paid"::NUMBER(14,2)     AS PAYER_PAID,
       EVENT_JSON:"payload":"secondary_paid"::NUMBER(14,2) AS SECONDARY_PAID,
       EVENT_JSON:"payload":"patient"::NUMBER(14,2)  AS PATIENT_RESPONSIBILITY,
       EVENT_JSON:"payload":"denied"::NUMBER(14,2)   AS DENIED,
       ARRAY_TO_STRING(EVENT_JSON:"payload":"denial_codes", ';') AS DENIAL_CODES,
       EVENT_JSON:"payload":"simulation"::STRING     AS SIMULATION_MODE
  FROM BILLING.RCM_EVENTS
 WHERE EVENT_TYPE IN ('remit_paid', 'remit_partial', 'remit_denied');

CREATE OR REPLACE VIEW BILLING.V_RCM_DENIED_LINES
COMMENT = 'Every denied service line from posted 835s, with its adjustment codes'
AS
SELECT e.ACCOUNT_ID,
       e.OCCURRED_AT                          AS POSTED_AT,
       e.EVENT_JSON:"payload":"payer"::STRING AS PAYER,
       l.VALUE:"code"::STRING                 AS CPT_HCPCS,
       l.VALUE:"denied"::NUMBER(14,2)         AS DENIED,
       ARRAY_TO_STRING(l.VALUE:"carc", ';')   AS ADJUSTMENT_CODES
  FROM BILLING.RCM_EVENTS e,
       LATERAL FLATTEN(INPUT => e.EVENT_JSON:"payload":"lines") l
 WHERE e.EVENT_TYPE IN ('remit_partial', 'remit_denied')
   AND l.VALUE:"denied"::NUMBER(14,2) > 0;
