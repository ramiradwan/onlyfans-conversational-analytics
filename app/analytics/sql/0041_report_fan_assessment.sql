CREATE INDEX nlp_report_sources_fan_coverage
 ON nlp_report_sources(account_ref,speaker_ref,coverage,unrepresentable) WHERE participant=1;
