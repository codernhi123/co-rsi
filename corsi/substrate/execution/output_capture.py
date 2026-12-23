# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Drain owned process output even when diagnostic persistence fails."""

import codecs
from threading import Thread

from corsi.substrate.telemetry.log_redaction import SecretStream
from corsi.substrate.telemetry.runtime_logging import AppendLog


class OutputCapture:
    def __init__(self, pipe, path, secrets):
        self.pipe = pipe
        self.sink = AppendLog(path, secrets)
        self.thread = Thread(target=self._drain, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _drain(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        secret_stream = SecretStream(self.sink.secrets)
        pending = ""
        dropping = False

        def pieces():
            while True:
                data = self.pipe.read(8192)
                if not data:
                    break
                yield secret_stream.feed(decoder.decode(data))
            yield secret_stream.feed(decoder.decode(b"", final=True), final=True)

        try:
            for piece in pieces():
                pending += piece
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    if not dropping:
                        if len(line) > 65536:
                            self.sink.write("[oversized diagnostic line omitted]\n")
                        else:
                            self.sink.write(line + "\n")
                    dropping = False
                if len(pending) > 65536:
                    if not dropping:
                        self.sink.write("[oversized diagnostic line omitted]\n")
                    pending = ""
                    dropping = True
            if pending and not dropping:
                self.sink.write(pending + "\n")
        except OSError:
            self.sink.mark_failed()
        finally:
            self.pipe.close()
            self.sink.close()

    def finish(self):
        # Escaped descendants are outside process-group ownership; don't wait forever.
        self.thread.join(timeout=1)
