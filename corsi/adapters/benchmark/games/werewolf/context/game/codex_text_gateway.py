# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Text-only policy on the platform's existing trusted Responses transport."""

from corsi.substrate.sandbox.gateways.responses import ResponsesGateway


class TextResponsesGateway(ResponsesGateway):
    @staticmethod
    def check_event(event):
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") not in ("message", "reasoning"):
            raise ValueError("Text conversation cannot execute model tool calls")

    def invoke(self, request, *, start_stream=None, observe_chunk=None):
        # The official runtime keeps its native thread and loop. Its built-in
        # tool declarations never cross this text-only model boundary.
        request = dict(request, tools=[], tool_choice="none", parallel_tool_calls=False)

        def observe(event):
            self.check_event(event)
            if observe_chunk is not None:
                observe_chunk(event)

        return super().invoke(request, start_stream=start_stream, observe_chunk=observe)

    async def _request(self, body, record, **options):
        body = dict(body)
        if body.get("max_output_tokens") is None:
            body.pop("max_output_tokens", None)
        return await super()._request(body, record, **options)

    def _terminal_result(self, terminal, record):
        for item in (terminal.get("response") or {}).get("output", []):
            self.check_event(dict(item=item))
        return super()._terminal_result(terminal, record)
