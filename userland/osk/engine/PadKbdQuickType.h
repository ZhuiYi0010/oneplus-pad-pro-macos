// SPDX-License-Identifier: BSD-2-Clause-Patent
// 纯 C++17 轻量离线英文高频前缀词库（Top 500）与 QuickType 候选推荐引擎。
// 严守安全红线：当输入框上下文为 Password 时硬熔断，返回 0 候选且不留存缓冲区。
#pragma once

#include <algorithm>
#include <array>
#include <cctype>
#include <string>
#include <string_view>
#include <vector>

#include "PadKbdLayout.h"

namespace pad::osk {

class QuickTypeEngine {
public:
    // Top 500 英文高频词表（按常用频率由高到低排列，全静态零 IO）
    static const std::vector<const char *> &lexicon() {
        static const std::vector<const char *> kWords = {
            "the", "be", "to", "of", "and", "a", "in", "that", "have", "i",
            "it", "for", "not", "on", "with", "he", "as", "you", "do", "at",
            "this", "but", "his", "by", "from", "they", "we", "say", "her", "she",
            "or", "an", "will", "my", "one", "all", "would", "there", "their", "what",
            "so", "up", "out", "if", "about", "who", "get", "which", "go", "me",
            "when", "make", "can", "like", "time", "no", "just", "him", "know", "take",
            "people", "into", "year", "your", "good", "some", "could", "them", "see", "other",
            "than", "then", "now", "look", "only", "come", "its", "over", "think", "also",
            "back", "after", "use", "two", "how", "our", "work", "first", "well", "way",
            "even", "new", "want", "because", "any", "these", "give", "day", "most", "us",
            "is", "are", "was", "were", "been", "has", "had", "did", "does", "done",
            "hello", "thanks", "thank", "please", "sorry", "yes", "okay", "sure", "great", "nice",
            "good", "morning", "afternoon", "evening", "night", "today", "tomorrow", "yesterday", "week", "month",
            "world", "apple", "macos", "ipad", "tablet", "oneplus", "screen", "touch", "keyboard", "mouse",
            "trackpad", "window", "system", "settings", "control", "center", "display", "battery", "power", "audio",
            "wifi", "bluetooth", "network", "internet", "browser", "safari", "mail", "notes", "messages", "calendar",
            "photos", "music", "video", "camera", "files", "finder", "terminal", "code", "xcode", "swift",
            "python", "build", "test", "tests", "debug", "release", "update", "install", "upgrade", "download",
            "upload", "search", "find", "replace", "copy", "paste", "cut", "undo", "redo", "select",
            "delete", "remove", "clear", "reset", "cancel", "confirm", "submit", "send", "reply", "forward",
            "open", "close", "save", "export", "import", "share", "print", "edit", "view", "show",
            "hide", "toggle", "switch", "mode", "docked", "floating", "portrait", "landscape", "layout", "theme",
            "light", "dark", "auto", "manual", "fast", "quick", "smooth", "smart", "native", "clean",
            "right", "left", "down", "top", "bottom", "front", "next", "previous", "last", "start",
            "stop", "pause", "resume", "play", "record", "check", "verify", "valid", "error", "warning",
            "info", "status", "ready", "active", "idle", "locked", "unlocked", "sleep", "wake", "reboot",
            "shutdown", "login", "logout", "account", "profile", "user", "admin", "guest", "server", "client",
            "local", "remote", "cloud", "sync", "backup", "restore", "device", "hardware", "driver", "kernel",
            "memory", "storage", "disk", "volume", "folder", "document", "image", "audio", "font", "color",
            "style", "size", "width", "height", "scale", "zoom", "rotate", "scroll", "swipe", "tap",
            "click", "press", "hold", "drag", "drop", "pinch", "spread", "gesture", "finger", "cursor",
            "here", "where", "why", "while", "before", "during", "between", "through", "under", "above",
            "again", "still", "always", "never", "often", "sometimes", "already", "almost", "enough", "around",
            "another", "every", "each", "many", "much", "more", "less", "few", "several", "both",
            "something", "anything", "nothing", "everything", "someone", "anyone", "everyone", "nobody", "home", "house",
            "office", "school", "company", "team", "group", "project", "task", "plan", "meeting", "call",
            "phone", "email", "address", "number", "name", "title", "subject", "message", "comment", "note",
            "report", "summary", "detail", "details", "list", "item", "table", "chart", "graph", "page",
            "book", "paper", "article", "story", "news", "blog", "post", "link", "site", "website",
            "app", "application", "program", "service", "tool", "feature", "option", "choice", "value", "result",
            "output", "input", "data", "model", "version", "build", "branch", "commit", "merge", "patch",
            "issue", "bug", "fix", "change", "changes", "review", "audit", "check", "pass", "fail",
            "true", "false", "null", "none", "zero", "three", "four", "five", "six", "seven",
            "eight", "nine", "ten", "hundred", "thousand", "million", "second", "minute", "hour", "moment",
            "happy", "glad", "fine", "better", "best", "worst", "easy", "hard", "simple", "complex",
            "small", "large", "big", "little", "long", "short", "high", "low", "full", "empty",
            "free", "busy", "available", "possible", "important", "different", "same", "similar", "special", "normal",
            "real", "actual", "current", "recent", "latest", "final", "total", "average", "public", "private",
            "help", "need", "should", "must", "might", "may", "let", "keep", "put", "set",
            "run", "read", "write", "speak", "talk", "ask", "answer", "tell", "listen", "watch",
            "wait", "move", "turn", "bring", "follow", "create", "design", "develop", "support", "improve",
        };
        return kWords;
    }

    // 根据输入前缀与当前上下文返回最多 maxCount 个补全候选（密码框硬熔断返回 0 候选）
    static std::vector<std::string> suggest(std::string_view buffer,
                                            InputContextKind context,
                                            size_t maxCount = 3) {
        if (context == InputContextKind::Password ||
            context == InputContextKind::Terminal ||
            context == InputContextKind::URL ||
            context == InputContextKind::Email ||
            context == InputContextKind::CJK ||
            maxCount == 0) {
            return {};
        }

        // 提取缓冲区尾部正在输入的英文单词前缀
        size_t end = buffer.size();
        size_t start = end;
        while (start > 0 && std::isalpha(static_cast<unsigned char>(buffer[start - 1]))) {
            --start;
        }
        const std::string_view rawPrefix = buffer.substr(start, end - start);
        if (rawPrefix.empty()) {
            return {};
        }

        const bool capitalizeFirst = std::isupper(static_cast<unsigned char>(rawPrefix[0])) != 0;
        bool allUpper = rawPrefix.size() > 1;
        std::string lowerPrefix;
        lowerPrefix.reserve(rawPrefix.size());
        for (char c : rawPrefix) {
            const unsigned char uc = static_cast<unsigned char>(c);
            if (!std::isupper(uc)) allUpper = false;
            lowerPrefix.push_back(static_cast<char>(std::tolower(uc)));
        }

        std::vector<std::string> results;
        results.reserve(maxCount);

        auto formatWord = [&](std::string_view word) {
            std::string out(word);
            if (allUpper) {
                for (char &c : out) c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
            } else if (capitalizeFirst && !out.empty()) {
                out[0] = static_cast<char>(std::toupper(static_cast<unsigned char>(out[0])));
            }
            return out;
        };

        auto pushUnique = [&](const std::string &cand) {
            for (const auto &existing : results) {
                if (existing == cand) return;
            }
            results.push_back(cand);
        };

        // 1. 优先精确匹配，紧跟最常用高频前缀补全
        bool exactFound = false;
        for (const char *w : lexicon()) {
            std::string_view sv(w);
            if (sv == lowerPrefix) {
                exactFound = true;
                break;
            }
        }
        if (exactFound) {
            pushUnique(formatWord(lowerPrefix));
        } else {
            // 第一候选保留用户当前原文，方便快捷确认
            pushUnique(std::string(rawPrefix));
        }

        for (const char *w : lexicon()) {
            if (results.size() >= maxCount) break;
            std::string_view sv(w);
            if (sv.size() >= lowerPrefix.size() && sv.substr(0, lowerPrefix.size()) == lowerPrefix) {
                pushUnique(formatWord(sv));
            }
        }

        return results;
    }

    // 计算当前末尾词前缀字符数（用于接受候选词时替换）
    static size_t trailingWordLength(std::string_view buffer) {
        size_t len = 0;
        for (size_t i = buffer.size(); i > 0; --i) {
            if (std::isalpha(static_cast<unsigned char>(buffer[i - 1]))) {
                ++len;
            } else {
                break;
            }
        }
        return len;
    }

    // 自动句首大写判定（空串、换行后、或 ". " / "! " / "? " 之后）
    static bool shouldAutoCapitalize(std::string_view buffer, InputContextKind context) {
        if (context != InputContextKind::Normal) {
            return false;
        }
        if (buffer.empty()) return true;
        if (buffer.back() == '\n') return true;
        if (buffer.size() >= 2 && buffer.back() == ' ') {
            const char prev = buffer[buffer.size() - 2];
            if (prev == '.' || prev == '!' || prev == '?') {
                return true;
            }
        }
        return false;
    }

    // 双空格句号判定（在 0.42s 内连续两次空格且此前输入为词尾字母/数字）
    static bool shouldConvertDoubleSpaceToPeriod(std::string_view buffer,
                                                 double dtSinceLastSpace,
                                                 bool lastCommittedWasWordChar,
                                                 InputContextKind context,
                                                 double maxGapSec = 0.42) {
        if (context != InputContextKind::Normal) return false;
        if (!lastCommittedWasWordChar) return false;
        if (dtSinceLastSpace < 0.0 || dtSinceLastSpace > maxGapSec) return false;
        return !buffer.empty() && buffer.back() == ' ';
    }
};

}  // namespace pad::osk
