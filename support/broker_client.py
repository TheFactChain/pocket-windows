"""Stdlib streaming Responses API client with bounded read-only tool execution."""
import http.client
import json
import time


def extract_json_object(text):
    """Parse a JSON object robustly even if wrapped in markdown fences, raw newlines, or missing opening prefix."""
    if not isinstance(text, str):
        raise ValueError('missing model text')
    cleaned = text.strip()
    if cleaned.startswith('```'):
        cleaned = cleaned.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
    for candidate in (cleaned, ('{"reply":"' + cleaned) if (not cleaned.startswith('{') and cleaned.endswith('}') and '"scope":' in cleaned) else ''):
        if not candidate:
            continue
        for strict in (True, False):
            try:
                obj = json.loads(candidate, strict=strict)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                pass
    for strict in (True, False):
        decoder = json.JSONDecoder(strict=strict)
        for idx, ch in enumerate(cleaned):
            if ch == '{':
                try:
                    obj, _ = decoder.raw_decode(cleaned, idx)
                    if isinstance(obj, dict):
                        return obj
                except ValueError:
                    continue
    raise ValueError('model did not return a JSON object')


def _post_stream(payload, inference_key, timeout=135):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    conn = http.client.HTTPConnection('127.0.0.1', 8793, timeout=timeout)
    try:
        conn.request('POST', '/v1/responses', body=body, headers={
            'Authorization': 'Bearer ' + inference_key,
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
        })
        resp = conn.getresponse()
        if resp.status != 200:
            detail = resp.read(512).decode('utf-8', errors='replace')
            raise RuntimeError('inference broker HTTP %d: %s' % (resp.status, detail))
        text_chunks = []
        completed_output = None
        buf = b''
        def _handle_line(raw_line):
            nonlocal completed_output
            line = raw_line.decode('utf-8', errors='replace').strip()
            if not line.startswith('data:'):
                return
            data_str = line[5:].strip()
            if not data_str or data_str == '[DONE]':
                return
            try:
                ev = json.loads(data_str)
            except ValueError:
                return
            if not isinstance(ev, dict):
                return
            etype = ev.get('type', '')
            if etype in ('error', 'response.failed', 'response.incomplete'):
                raise RuntimeError('upstream stream failed: ' + etype)
            if etype == 'response.output_text.delta' and isinstance(ev.get('delta'), str):
                text_chunks.append(ev['delta'])
            elif etype == 'response.completed' and isinstance(ev.get('response'), dict):
                completed_output = ev['response'].get('output')

        while True:
            chunk = resp.read(8192)
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                raw_line, buf = buf.split(b'\n', 1)
                _handle_line(raw_line)
        if buf:
            _handle_line(buf)
        if completed_output is None:
            raise RuntimeError('incomplete upstream SSE stream')
        calls = []
        out_texts = []
        for item in completed_output:
            if not isinstance(item, dict):
                continue
            itype = item.get('type')
            if itype == 'function_call':
                calls.append(item)
            elif itype == 'message':
                for part in item.get('content', []):
                    if isinstance(part, dict) and part.get('type') in ('output_text', 'text') and isinstance(part.get('text'), str):
                        out_texts.append(part['text'])
        final_text = ''.join(out_texts).strip() or ''.join(text_chunks).strip()
        return final_text, calls
    finally:
        conn.close()


def run_responses_loop(model, instructions, user_content, inference_key, tools=None, tool_executor=None, max_rounds=4):
    """Run up to max_rounds of Responses API calls with strict read-only tool execution."""
    if isinstance(user_content, list):
        conv_input = [{'role': 'user', 'content': [
            {'type': 'input_text', 'text': p['text']} if p.get('type') == 'text'
            else {'type': 'input_image', 'image_url': p['image_url']['url']}
            for p in user_content
        ]}]
    else:
        conv_input = [{'role': 'user', 'content': [{'type': 'input_text', 'text': str(user_content)}]}]

    deadline = time.monotonic() + 128.0
    text = ''
    for round_idx in range(max_rounds):
        remaining = max(10.0, deadline - time.monotonic())
        if deadline - time.monotonic() <= 2.0:
            raise RuntimeError('support loop deadline exceeded')
        payload = {
            'model': model,
            'stream': True,
            'instructions': instructions,
            'input': conv_input,
        }
        if tools and round_idx < max_rounds - 1:
            payload['tools'] = tools
        text, calls = _post_stream(payload, inference_key, timeout=remaining)
        if not calls or tool_executor is None:
            return text
        for call in calls:
            conv_input.append({
                'type': 'function_call',
                'call_id': call.get('call_id', ''),
                'name': call.get('name', ''),
                'arguments': call.get('arguments', '{}'),
            })
            try:
                args = json.loads(call.get('arguments') or '{}')
            except ValueError:
                args = {}
            try:
                result = tool_executor(call.get('name', ''), args)
            except Exception as err:
                result = {'error': type(err).__name__}
            conv_input.append({
                'type': 'function_call_output',
                'call_id': call.get('call_id', ''),
                'output': json.dumps(result, ensure_ascii=False)[:12000],
            })
    return text
