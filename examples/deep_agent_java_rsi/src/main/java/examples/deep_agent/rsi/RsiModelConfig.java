/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
 */

package examples.deep_agent.rsi;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * 解析模型连接配置，供 CO-RSI 逐题拉起本进程时注入真实模型。
 *
 * <p>每个键的解析顺序：
 * <ol>
 *   <li>环境变量 {@code API_BASE} / {@code OPENAI_BASE_URL}、{@code API_KEY} /
 *       {@code OPENAI_API_KEY}、{@code MODEL_PROVIDER}、{@code MODEL_NAME}、
 *       {@code LLM_SSL_VERIFY}；</li>
 *   <li>配置文件：系统属性 {@code openjiuwen.example.config}、环境变量
 *       {@code OPENJIUWEN_API_CONFIG}、当前目录 {@code apiconfig.json}、
 *       classpath 内置 {@code apiconfig.json}；</li>
 *   <li>仅 {@code MODEL_PROVIDER} 与 SSL 开关有默认值，其余缺失直接报错。</li>
 * </ol>
 */
public final class RsiModelConfig {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    private static final String DEFAULT_MODEL_PROVIDER = "OpenAI";

    private static volatile Map<String, String> fileConfig;

    private RsiModelConfig() {
    }

    /**
     * 模型连接参数。
     *
     * @param apiBase    OpenAI 兼容的 API 根地址
     * @param apiKey     API Key
     * @param provider   客户端类型，例如 OpenAI
     * @param model      模型名
     * @param sslVerify  是否校验 SSL 证书
     */
    public record ModelSettings(String apiBase, String apiKey, String provider, String model,
            boolean sslVerify) {
    }

    /**
     * 读取模型配置；缺少必要项时抛出 {@link IllegalStateException}。
     *
     * @return 模型连接参数
     */
    public static ModelSettings load() {
        return new ModelSettings(
                required("API_BASE", "OPENAI_BASE_URL"),
                required("API_KEY", "OPENAI_API_KEY"),
                modelProvider(),
                required("MODEL_NAME"),
                sslVerify());
    }

    private static String modelProvider() {
        String value = optional("MODEL_PROVIDER");
        return value == null ? DEFAULT_MODEL_PROVIDER : value;
    }

    private static boolean sslVerify() {
        String env = System.getenv("LLM_SSL_VERIFY");
        if (env != null && !env.isBlank()) {
            return Boolean.parseBoolean(env);
        }
        return Boolean.parseBoolean(loadFile().getOrDefault("LLM_SSL_VERIFY", "true"));
    }

    private static String required(String... keys) {
        String value = optional(keys);
        if (value == null || value.isBlank()) {
            throw new IllegalStateException("缺少模型配置 " + keys[0]
                    + "：可设置同名环境变量，或在 apiconfig.json 中填写。");
        }
        return value;
    }

    private static String optional(String... keys) {
        for (String name : keys) {
            String env = System.getenv(name);
            if (env != null && !env.isBlank()) {
                return env;
            }
        }
        Map<String, String> file = loadFile();
        for (String name : keys) {
            String value = file.get(name);
            if (value != null && !value.isBlank()) {
                return value;
            }
        }
        return null;
    }

    private static Map<String, String> loadFile() {
        if (fileConfig == null) {
            synchronized (RsiModelConfig.class) {
                if (fileConfig == null) {
                    fileConfig = readFile();
                }
            }
        }
        return fileConfig;
    }

    private static Map<String, String> readFile() {
        for (Path candidate : candidates()) {
            Path path = candidate.toAbsolutePath().normalize();
            if (Files.isRegularFile(path)) {
                try (InputStream in = Files.newInputStream(path)) {
                    return MAPPER.readValue(in, new TypeReference<Map<String, String>>() {
                    });
                } catch (IOException e) {
                    throw new IllegalStateException("读取模型配置失败: " + path, e);
                }
            }
        }
        try (InputStream in = RsiModelConfig.class.getClassLoader()
                .getResourceAsStream("apiconfig.json")) {
            if (in != null) {
                return MAPPER.readValue(in, new TypeReference<Map<String, String>>() {
                });
            }
        } catch (IOException e) {
            throw new IllegalStateException("读取 classpath 模型配置失败", e);
        }
        return Map.of();
    }

    private static List<Path> candidates() {
        List<Path> paths = new ArrayList<>();
        String property = System.getProperty("openjiuwen.example.config");
        if (property != null && !property.isBlank()) {
            paths.add(Path.of(property));
        }
        String env = System.getenv("OPENJIUWEN_API_CONFIG");
        if (env != null && !env.isBlank()) {
            paths.add(Path.of(env));
        }
        paths.add(Path.of("apiconfig.json"));
        return paths;
    }
}
