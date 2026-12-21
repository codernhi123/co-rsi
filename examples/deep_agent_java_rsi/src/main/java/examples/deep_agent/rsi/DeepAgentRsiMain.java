/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
 */

package examples.deep_agent.rsi;

import com.fasterxml.jackson.databind.ObjectMapper;

import com.openjiuwen.core.runner.Runner;
import com.openjiuwen.core.runner.RunnerConfig;
import com.openjiuwen.core.session.AgentSession;
import com.openjiuwen.core.session.AgentSessionApi;
import com.openjiuwen.core.session.checkpointer.CheckpointerFactory;
import com.openjiuwen.core.session.checkpointer.InMemoryCheckpointer;
import com.openjiuwen.core.session.stream.OutputSchema;
import com.openjiuwen.core.singleagent.schema.AgentCard;
import com.openjiuwen.harness.deep_agent.DeepAgent;
import com.openjiuwen.harness.factory.HarnessFactory;
import com.openjiuwen.harness.schema.config.DeepAgentConfig;
import com.openjiuwen.harness.workspace.Workspace;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * DeepAgent 单题执行器：供 CO-RSI 逐题拉起，完成评测与提示词演进。
 *
 * <p>CO-RSI 的 Target 适配器（corsi/deepagent_java_task.py）为每道题启动一个本进程：
 * <pre>
 *   java -jar deep-agent-rsi-0.1.0.jar \
 *        --resources &lt;候选快照目录&gt; \
 *        --query-file &lt;题目文件&gt; \
 *        --out &lt;结果 JSON&gt; \
 *        --timeout-seconds 300
 * </pre>
 * 进程只做一题：读取系统提示词与参数、执行一次 DeepAgent 流式调用、把答案与 token
 * 用量写入 JSON。退出码：0 成功；2 参数或配置错误；3 运行时失败；4 超时。
 */
public final class DeepAgentRsiMain {

    private static final Logger LOG = LoggerFactory.getLogger(DeepAgentRsiMain.class);

    private static final ObjectMapper MAPPER = new ObjectMapper();

    /** trace 中单条文本的最大字符数，避免评测证据膨胀。 */
    private static final int TRACE_TEXT_LIMIT = 600;

    /** trace 保留的最大条目数。 */
    private static final int TRACE_ENTRY_LIMIT = 60;

    private DeepAgentRsiMain() {
    }

    /**
     * 进程入口。
     *
     * @param args 命令行参数
     */
    public static void main(String[] args) {
        long startedAt = System.nanoTime();
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("schema_version", 1);
        result.put("answer", "");
        result.put("error", null);
        Path outPath = null;
        int exitCode = 0;
        AtomicBoolean finished = new AtomicBoolean(false);
        Thread watchdog = null;
        try {
            Map<String, String> options = parseArgs(args);
            outPath = options.containsKey("out") ? Path.of(options.get("out")) : null;
            Path resources = Path.of(required(options, "resources"));
            String query = readQuery(options);
            RsiAgentSettings settings = RsiAgentSettings.load(resources);
            int timeoutSeconds = intOption(options, "timeout-seconds", 300);
            watchdog = startWatchdog(timeoutSeconds, finished);
            RsiModelConfig.ModelSettings model = RsiModelConfig.load();

            LOG.info("单题执行开始: resources={}, 模型={}", resources, model.model());
            TaskOutcome outcome = execute(query, settings, model, timeoutSeconds);
            result.put("answer", outcome.answer());
            result.put("usage", outcome.usage());
            result.put("trace", outcome.trace());
            result.put("chunk_types", outcome.chunkTypes());
            result.put("model", model.model());
            result.put("iterations", outcome.modelCalls());
            result.put("system_prompt_sha256", sha256(settings.composedSystemPrompt()));
            if (outcome.error() != null) {
                result.put("error", outcome.error());
                exitCode = 3;
            }
        } catch (IllegalArgumentException | IllegalStateException | IOException e) {
            result.put("error", e.getClass().getSimpleName() + ": " + e.getMessage());
            exitCode = 2;
        } catch (Throwable t) {
            result.put("error", t.getClass().getSimpleName() + ": " + t.getMessage());
            exitCode = 3;
            LOG.warn("单题执行失败", t);
        } finally {
            finished.set(true);
            if (watchdog != null) {
                watchdog.interrupt();
            }
            result.put("elapsed_ms", (System.nanoTime() - startedAt) / 1_000_000L);
            if (!emit(result, outPath) && exitCode == 0) {
                exitCode = 3;
            }
        }
        System.exit(exitCode);
    }

    /**
     * 执行一次 DeepAgent 流式调用并汇总答案与用量。
     *
     * @param query          用户问题
     * @param settings       候选资源设置
     * @param model          模型连接参数
     * @param timeoutSeconds 进程级超时（秒）
     * @return 执行结果
     * @throws IOException 工作目录创建失败时抛出
     */
    private static TaskOutcome execute(String query, RsiAgentSettings settings,
            RsiModelConfig.ModelSettings model, int timeoutSeconds) throws IOException {
        Path workspace = Files.createTempDirectory("deep-agent-rsi-");
        CheckpointerFactory.setDefaultCheckpointer(new InMemoryCheckpointer());
        Runner.setConfig(RunnerConfig.DEFAULT);
        Runner.start().toCompletableFuture().join();
        DeepAgent agent = null;
        try {
            Map<String, Object> modelConfig = new LinkedHashMap<>();
            modelConfig.put("model", model.model());
            modelConfig.put("temperature", settings.temperature());
            modelConfig.put("max_tokens", settings.maxTokens());
            Map<String, Object> backendConfig = new LinkedHashMap<>();
            backendConfig.put("client_provider", model.provider());
            backendConfig.put("api_key", model.apiKey());
            backendConfig.put("api_base", model.apiBase());
            backendConfig.put("verify_ssl", model.sslVerify());

            DeepAgentConfig config = DeepAgentConfig.builder()
                    .enableTaskLoop(settings.enableTaskLoop())
                    .enableTaskPlanning(settings.enableTaskPlanning())
                    .enableTenantIsolation(false)
                    .restrictToWorkDir(settings.restrictToWorkDir())
                    .workspacePath(workspace.toString())
                    .systemPrompt(settings.composedSystemPrompt())
                    .maxIterations(settings.maxIterations())
                    .completionTimeout((double) Math.max(30, timeoutSeconds - 15))
                    .language(settings.language())
                    .model(modelConfig)
                    .backend(backendConfig)
                    .build();
            AgentCard card = AgentCard.builder()
                    .id("deep_agent_rsi")
                    .name("deep_agent_rsi")
                    .description("CO-RSI 单题评测用 DeepAgent")
                    .build();
            agent = HarnessFactory.createDeepAgent(card, config,
                    Workspace.builder().rootPath(workspace.toString()).language(settings.language())
                            .build());

            String sessionId = "rsi_" + System.nanoTime();
            AgentSessionApi session = AgentSession.createAgentSession(sessionId, null, agent.getCard());
            Map<String, Object> inputs = new LinkedHashMap<>();
            inputs.put("query", query);
            inputs.put("conversation_id", sessionId);
            return consume(Runner.runAgentStreaming(agent, inputs, session, null, null));
        } finally {
            if (agent != null) {
                try {
                    agent.close();
                } catch (Exception e) {
                    LOG.debug("关闭 DeepAgent 失败", e);
                }
            }
            try {
                Runner.stop().toCompletableFuture().join();
            } catch (Exception e) {
                LOG.debug("停止 Runner 失败", e);
            }
            try {
                CheckpointerFactory.setDefaultCheckpointer(null);
            } catch (Exception e) {
                LOG.debug("重置 checkpointer 失败", e);
            }
        }
    }

    private static TaskOutcome consume(Iterator<Object> stream) {
        long inputTokens = 0;
        long outputTokens = 0;
        long totalTokens = 0;
        int modelCalls = 0;
        String answer = null;
        StringBuilder streamed = new StringBuilder();
        String error = null;
        List<Map<String, Object>> trace = new ArrayList<>();
        Map<String, Integer> chunkTypes = new LinkedHashMap<>();
        while (stream.hasNext()) {
            Object chunk = stream.next();
            if (!(chunk instanceof OutputSchema schema)) {
                continue;
            }
            String type = schema.getType();
            chunkTypes.merge(String.valueOf(type), 1, Integer::sum);
            Object payload = schema.getPayload();
            if ("llm_usage".equals(type)) {
                modelCalls++;
                Map<?, ?> usage = payload instanceof Map<?, ?> map
                        && map.get("usage_metadata") instanceof Map<?, ?> metadata ? metadata : null;
                if (usage != null) {
                    inputTokens += count(usage.get("input_tokens"));
                    outputTokens += count(usage.get("output_tokens"));
                    totalTokens += count(usage.get("total_tokens"));
                }
                trace.add(entry("llm_usage", "", ""));
            } else if ("answer".equals(type)) {
                answer = deepAnswer(payload);
                trace.add(entry("answer", answer, summarize(payload)));
            } else if ("error".equals(type)) {
                error = payload instanceof Map<?, ?> map
                        ? String.valueOf(map.get("output")) : String.valueOf(payload);
                trace.add(entry("error", error, ""));
            } else if ("tool_output".equals(type)) {
                trace.add(entry("tool_output", text(payload), ""));
            } else if ("llm_output".equals(type)) {
                String content = text(payload);
                streamed.append(content);
                trace.add(entry("llm_output", content, ""));
            }
            if (trace.size() > TRACE_ENTRY_LIMIT) {
                trace.remove(0);
            }
        }
        String finalAnswer = answer != null ? answer : streamed.toString();
        Map<String, Object> usage = new LinkedHashMap<>();
        usage.put("prompt_tokens", inputTokens);
        usage.put("completion_tokens", outputTokens);
        usage.put("total_tokens", totalTokens);
        usage.put("model_calls", modelCalls);
        return new TaskOutcome(finalAnswer, usage, trace, modelCalls, error, chunkTypes);
    }

    /**
     * 从流式 answer 帧中提取最终答案：payload.output 是完整结果 Map，文本在其 output 键。
     *
     * @param payload answer 帧的 payload
     * @return 答案文本
     */
    private static String deepAnswer(Object payload) {
        Object value = payload;
        for (int depth = 0; depth < 4; depth++) {
            if (!(value instanceof Map<?, ?> map)) {
                break;
            }
            Object next = map.get("output") != null ? map.get("output") : map.get("content");
            if (next == null) {
                break;
            }
            value = next;
        }
        return value == null ? "" : String.valueOf(value);
    }

    private static String text(Object payload) {
        if (payload instanceof Map<?, ?> map) {
            Object content = map.get("content");
            return content == null ? "" : truncate(String.valueOf(content));
        }
        return payload == null ? "" : truncate(String.valueOf(payload));
    }

    private static Map<String, Object> entry(String type, String content, String detail) {
        Map<String, Object> row = new LinkedHashMap<>();
        row.put("type", type);
        if (content != null && !content.isEmpty()) {
            row.put("content", truncate(content));
        }
        if (detail != null && !detail.isEmpty()) {
            row.put("detail", truncate(detail));
        }
        return row;
    }

    private static String summarize(Object payload) {
        if (!(payload instanceof Map<?, ?> map)) {
            return "";
        }
        List<String> parts = new ArrayList<>();
        for (String key : new String[] {"result_type", "rejected", "failure", "error", "status"}) {
            if (map.get(key) != null) {
                parts.add(key + "=" + map.get(key));
            }
        }
        return String.join("; ", parts);
    }

    private static String truncate(String value) {
        String oneLine = value.replace("\r", " ").replace("\n", " ");
        return oneLine.length() <= TRACE_TEXT_LIMIT
                ? oneLine : oneLine.substring(0, TRACE_TEXT_LIMIT) + "...";
    }

    private static long count(Object value) {
        return value instanceof Number number ? number.longValue() : 0L;
    }

    private static Thread startWatchdog(int timeoutSeconds, AtomicBoolean finished) {
        Thread thread = new Thread(() -> {
            try {
                Thread.sleep(Math.max(1, timeoutSeconds) * 1000L);
            } catch (InterruptedException e) {
                return;
            }
            if (!finished.get()) {
                System.err.println("单题执行超过 " + timeoutSeconds + " 秒，强制终止");
                Runtime.getRuntime().halt(4);
            }
        }, "rsi-watchdog");
        thread.setDaemon(true);
        thread.start();
        return thread;
    }

    private static boolean emit(Map<String, Object> result, Path outPath) {
        try {
            String json = MAPPER.writerWithDefaultPrettyPrinter().writeValueAsString(result);
            if (outPath != null) {
                Path parent = outPath.toAbsolutePath().getParent();
                if (parent != null) {
                    Files.createDirectories(parent);
                }
                Files.writeString(outPath, json, StandardCharsets.UTF_8);
            }
            System.out.println(json);
            return true;
        } catch (IOException e) {
            System.err.println("写入结果失败: " + e.getMessage());
            return false;
        }
    }

    private static String sha256(String value) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(digest.digest(value.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException e) {
            return "";
        }
    }

    private static String readQuery(Map<String, String> options) throws IOException {
        if (options.containsKey("query")) {
            return options.get("query");
        }
        return Files.readString(Path.of(required(options, "query-file")), StandardCharsets.UTF_8);
    }

    private static String required(Map<String, String> options, String name) {
        String value = options.get(name);
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException("缺少参数 --" + name);
        }
        return value;
    }

    private static int intOption(Map<String, String> options, String name, int fallback) {
        String value = options.get(name);
        if (value == null || value.isBlank()) {
            return fallback;
        }
        try {
            return Integer.parseInt(value.trim());
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException("参数 --" + name + " 必须是整数");
        }
    }

    private static Map<String, String> parseArgs(String[] args) {
        Map<String, String> options = new LinkedHashMap<>();
        for (int index = 0; index < args.length; index++) {
            String current = args[index];
            if (!current.startsWith("--")) {
                throw new IllegalArgumentException("无法识别的参数: " + current);
            }
            String name = current.substring(2);
            if (index + 1 < args.length && !args[index + 1].startsWith("--")) {
                options.put(name, args[++index]);
            } else {
                options.put(name, "true");
            }
        }
        return options;
    }

    /**
     * 一次单题执行的结果。
     *
     * @param answer     最终答案文本
     * @param usage      token 用量
     * @param trace      流式事件摘要
     * @param modelCalls 模型调用次数
     * @param error      流内错误，成功时为 null
     * @param chunkTypes 流式帧类型计数
     */
    record TaskOutcome(String answer, Map<String, Object> usage,
            List<Map<String, Object>> trace, int modelCalls, String error,
            Map<String, Integer> chunkTypes) {
    }
}
