"""Requests shared by synthetic API and canonical source fixtures."""

CONTEXT = "/api/v1/insights/questions/evidence/context"


def card_request(reference):
    data = reference if isinstance(reference, dict) else reference.model_dump(mode="json")
    request = dict(reference=data, request_version="analytics-findings-request.v1", include_reply=True)
    if "report_publication" in data:
        request["expected_publication_id"] = data["report_publication"]
    return request


def post_card(client, reference):
    return client.post(CONTEXT, json=card_request(reference))


def card_item(response):
    body = response.json()
    return body["items"][body["anchor_index"]]


def read_card(resources, policy, reference, **options):
    return resources.evidence_context(policy, card_request(reference), **options)
