from plain_data_layer.runner.clean import _match_keywords


def match_terms(record: dict, terms: list, fields: list[str], rule_version: str = "kw-v1"):
    return _match_keywords(record, {"terms": terms, "fields": fields, "rule_version": rule_version})
