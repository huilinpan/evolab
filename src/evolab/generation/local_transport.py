"""One bounded loopback chat protocol. No URL input, proxy discovery, credentials or redirects."""
from http.client import HTTPConnection, HTTPException
import json

from evolab.evidence import decode_json
from evolab.generation.function_workflow import FunctionProvider
from evolab.generation.proposals import ProposalError

MAX_BODY = 131072


def payload(model, request, limit):
    messages = [{"role":"system","content":FunctionProvider.system},
                {"role":"user","content":json.dumps(request,ensure_ascii=False,allow_nan=False)}]
    data = json.dumps(dict(model=model,messages=messages,max_tokens=limit,
                           response_format={"type":"json_object"},temperature=0.7,stream=False),
                      ensure_ascii=False,allow_nan=False).encode()
    if len(data)>1048576:
        raise ProposalError("request_too_large")
    return data


def exchange(port, body, timeout, fixture):
    """Exactly one POST to the controller-approved port, always on IPv4 loopback."""
    if type(port) is not int or not 1024<=port<=65535:
        raise ProposalError("model_unavailable")
    client = HTTPConnection("127.0.0.1",port,timeout=timeout)
    try:
        path = "/fixture/chat" if fixture else "/v1/chat/completions"
        client.request("POST",path,body,{"Content-Type":"application/json","Accept":"application/json",
                                       "Connection":"close"})
        with client.getresponse() as response:
            if response.status!=200:
                raise ProposalError("model_error")
            if (response.headers.get_content_type()!="application/json"
                    or fixture and response.getheader("X-EvoLab-Fixture")!="1"
                    or response.getheader("Content-Encoding") is not None
                    or response.length is not None and response.length>MAX_BODY):
                raise ProposalError("invalid_response")
            raw = response.read(MAX_BODY+1)
            if response.length not in (0,None) or len(raw)>MAX_BODY:
                raise ProposalError("invalid_response")
            return raw
    except HTTPException:
        raise ProposalError("model_error") from None
    finally:
        client.close()


def simulate(body, recorded):
    """In-process cloud test double. No URL, key lookup or outbound transport."""
    request = decode_json(body)
    content = json.dumps(recorded,ensure_ascii=False,allow_nan=False)
    return json.dumps(dict(model=request["model"],choices=[dict(finish_reason="stop",
                      message=dict(role="assistant",content=content))]),ensure_ascii=False).encode()


def usage_fields(raw, limit):
    if raw is None:
        return None
    if (type(raw) is not dict or not set(raw)<={"prompt_tokens","completion_tokens","total_tokens"}
            or any(type(n) is not int or not 0<=n<=2**31-1 for n in raw.values())
            or raw.get("completion_tokens",0)>limit
            or len(raw)==3 and raw["total_tokens"]!=raw["prompt_tokens"]+raw["completion_tokens"]):
        raise ValueError("invalid usage")
    return raw or None


def parse_response(raw, model, limit, call):
    if not isinstance(raw,bytes) or len(raw)>MAX_BODY:
        raise ValueError("invalid response length")
    data = decode_json(raw)
    if (type(data) is not dict or not {"model","choices"}<=set(data)<=
            {"model","choices","usage","id","created","object","system_fingerprint"}
            or data["model"]!=model or type(data["choices"]) is not list):
        raise ValueError("invalid response")
    call["usage"] = usage_fields(data.get("usage"),limit)
    choice, = data["choices"]
    if (type(choice) is not dict or not {"finish_reason","message"}<=set(choice)<=
            {"finish_reason","message","index","logprobs"} or choice["finish_reason"]!="stop"
            or type(choice.get("index",0)) is not int or choice.get("index",0)!=0):
        raise ValueError("truncated or ambiguous response")
    message = choice["message"]
    if (type(message) is not dict or set(message)!={"role","content"}
            or message["role"]!="assistant" or type(message["content"]) is not str):
        raise ValueError("invalid assistant content")
    return decode_json(message["content"].encode())
