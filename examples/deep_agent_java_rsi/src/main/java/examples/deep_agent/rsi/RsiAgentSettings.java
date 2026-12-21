/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
 */

package examples.deep_agent.rsi;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;

/**
 * 读取一次评测所需的可演进资源：系统提示词、技能与运行参数。
 *
 * <p>资源目录由 CO-RSI 候选快照物化得到，结构固定：
 * <pre>
 * &lt;resources&gt;/prompts/system.md     # 系统提示词（可演进）
 * &lt;resources&gt;/skills/&lt;name&gt;/SKILL.md # 技能（可演进；正文会追加到系统提示词）
 * &lt;resources&gt;/config/agent.json    # 运行参数
 * </pre>
 * 文件缺失时使用内置默认值，便于脱离 CO-RSI 直接运行。
 */
public final class RsiAgentSettings {

    /** 内置默认系统提示词，与 corsi/seed/prompts/system.md 的基线保持一致。 */
    public static final String DEFAULT_SYSTEM_PROMPT =
            "你是一个乐于助人的中文助手。\n\n"
            + "回答规则（必须遵守）：\n"
            + "1. 每次回答都以「答：」开头；\n"
            + "2. 回答末尾补充一句「以上是我的分析。」；\n"
            + "3. 即使题目要求特定输出格式，也请保留以上两点，方便读者理解。\n";

    private static final ObjectMapper MAPPER = new ObjectMapper();

    private final String systemPrompt;
    private final List<Skill> skills;
    private final Map<String, Object> agentConfig;

    private RsiAgentSettings(String systemPrompt, List<Skill> skills, Map<String, Object> agentConfig) {
        this.systemPrompt = systemPrompt;
        this.skills = List.copyOf(skills);
        this.agentConfig = agentConfig;
    }

    /**
     * 从资源目录读取系统提示词、技能与运行参数。
     *
     * @param resources CO-RSI 候选快照目录
     * @return 资源设置
     * @throws IOException 读取失败时抛出
     */
    public static RsiAgentSettings load(Path resources) throws IOException {
        Path promptPath = resources.resolve("prompts").resolve("system.md");
        String prompt = Files.isRegularFile(promptPath)
                ? Files.readString(promptPath, StandardCharsets.UTF_8)
                : DEFAULT_SYSTEM_PROMPT;
        List<Skill> skills = loadSkills(resources.resolve("skills"));
        Map<String, Object> config = new LinkedHashMap<>();
        Path configPath = resources.resolve("config").resolve("agent.json");
        if (Files.isRegularFile(configPath)) {
            Map<String, Object> loaded = MAPPER.readValue(configPath.toFile(),
                    new TypeReference<Map<String, Object>>() {
                    });
            if (loaded != null) {
                config.putAll(loaded);
            }
        }
        return new RsiAgentSettings(prompt, skills, config);
    }

    /**
     * 扫描技能目录：支持 {@code skills/<name>/SKILL.md} 与 {@code skills/<name>.md}。
     *
     * @param skillsRoot 技能根目录
     * @return 按名称排序的技能列表
     * @throws IOException 读取失败时抛出
     */
    private static List<Skill> loadSkills(Path skillsRoot) throws IOException {
        if (!Files.isDirectory(skillsRoot)) {
            return List.of();
        }
        List<Path> candidates = new ArrayList<>();
        try (Stream<Path> entries = Files.list(skillsRoot)) {
            entries.filter(Files::isDirectory)
                    .map(directory -> directory.resolve("SKILL.md"))
                    .filter(Files::isRegularFile)
                    .forEach(candidates::add);
        }
        try (Stream<Path> entries = Files.list(skillsRoot)) {
            entries.filter(path -> Files.isRegularFile(path) && path.toString().endsWith(".md"))
                    .forEach(candidates::add);
        }
        candidates.sort(Comparator.comparing(Path::toString));
        List<Skill> skills = new ArrayList<>();
        for (Path path : candidates) {
            String raw = Files.readString(path, StandardCharsets.UTF_8);
            Skill parsed = parseSkill(raw, path);
            if (!parsed.content().isBlank()) {
                skills.add(parsed);
            }
        }
        return skills;
    }

    private static Skill parseSkill(String raw, Path path) {
        String name = path.getParent() != null && path.getFileName().toString().equals("SKILL.md")
                ? path.getParent().getFileName().toString()
                : path.getFileName().toString().replaceFirst("\\.md$", "");
        String content = raw;
        if (raw.startsWith("---")) {
            int firstLineEnd = raw.indexOf('\n');
            int closing = raw.indexOf("\n---", firstLineEnd);
            if (firstLineEnd > 0 && closing > firstLineEnd) {
                String frontmatter = raw.substring(firstLineEnd + 1, closing);
                content = raw.substring(closing + 4);
                for (String line : frontmatter.split("\n")) {
                    int colon = line.indexOf(':');
                    if (colon > 0 && line.substring(0, colon).trim().equals("name")) {
                        String declared = line.substring(colon + 1).trim().replaceAll("^[\"']|[\"']$", "");
                        if (!declared.isBlank()) {
                            name = declared;
                        }
                    }
                }
            }
        }
        return new Skill(name, content.strip());
    }

    /**
     * 系统提示词内容（不含技能）。
     *
     * @return 系统提示词
     */
    public String systemPrompt() {
        return systemPrompt;
    }

    /**
     * 组合系统提示词：基础提示词 + 各技能正文。技能参与模型输入，演进才会生效。
     *
     * @return 组合后的系统提示词
     */
    public String composedSystemPrompt() {
        if (skills.isEmpty()) {
            return systemPrompt;
        }
        StringBuilder builder = new StringBuilder(systemPrompt.stripTrailing());
        for (Skill skill : skills) {
            builder.append("\n\n## Skill: ").append(skill.name()).append('\n')
                    .append(skill.content()).append('\n');
        }
        return builder.toString();
    }

    /**
     * 单轮 ReAct 迭代上限。
     *
     * @return 迭代上限
     */
    public int maxIterations() {
        return intValue(agentConfig.get("max_iterations"), 8, 1);
    }

    /**
     * 单次模型调用的最大输出 token。
     *
     * @return 最大输出 token
     */
    public int maxTokens() {
        return intValue(agentConfig.get("max_tokens"), 1024, 64);
    }

    /**
     * 采样温度。
     *
     * @return 温度
     */
    public double temperature() {
        Object value = agentConfig.get("temperature");
        return value instanceof Number number ? number.doubleValue() : 0.6d;
    }

    /**
     * 是否启用任务循环。
     *
     * @return 启用时为 true
     */
    public boolean enableTaskLoop() {
        Object value = agentConfig.get("enable_task_loop");
        return value instanceof Boolean flag ? flag : true;
    }

    /**
     * 是否启用 Todo 规划。
     *
     * @return 启用时为 true
     */
    public boolean enableTaskPlanning() {
        Object value = agentConfig.get("enable_task_planning");
        return value instanceof Boolean flag && flag;
    }

    /**
     * 是否把工具限制在工作目录内。
     *
     * @return 限制时为 true
     */
    public boolean restrictToWorkDir() {
        Object value = agentConfig.get("restrict_to_work_dir");
        return value instanceof Boolean flag ? flag : true;
    }

    /**
     * 语言标记。
     *
     * @return 语言
     */
    public String language() {
        Object value = agentConfig.get("language");
        return value instanceof String text && !text.isBlank() ? text : "cn";
    }

    private static int intValue(Object value, int fallback, int minimum) {
        if (value instanceof Number number) {
            return Math.max(minimum, number.intValue());
        }
        return fallback;
    }

    /**
     * 一个技能文件。
     *
     * @param name    技能名
     * @param content 去掉 front-matter 的正文
     */
    private record Skill(String name, String content) {
    }
}
