// SPDX-License-Identifier: BSD-2-Clause-Patent
// 一加平板 Pro（OPD2404）Liquid Glass 虚拟键盘纯 C++17 核心交互引擎：
// - 6KRO 多点并发与 Rollover 抢先提交（零吞字、零乱序）；
// - Key Flicks 下划快输（14–18 pt，±35°）；
// - 440 ms 长按变体气泡与横滑选定；
// - 220 ms 空格 2D 光标触控板（stepX=11pt, stepY=18pt 带速度增益 + 第 2 指 Shift 文本选区）；
// - 退格连续加速删除与左滑 Option+Backspace 整词删除；
// - 三态修饰键（One-Shot / Double-Tap Locked / Physical Chord）与 Chord Slide 滑指组合键。
#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

#include "PadKbdGeometry.h"
#include "PadKbdLayout.h"
#include "PadKbdQuickType.h"

namespace pad::osk {

enum class ModifierState : int {
    Off = 0,
    OneShot = 1,
    Locked = 2,
};

struct ModifierTracker {
    std::unordered_map<uint8_t, ModifierState> states;
    std::unordered_map<uint8_t, double> lastTapSec;
    uint8_t heldMask = 0;

    ModifierState state(uint8_t bit) const {
        auto it = states.find(bit);
        return it == states.end() ? ModifierState::Off : it->second;
    }

    void setState(uint8_t bit, ModifierState st) {
        states[bit] = st;
    }

    uint8_t stickyMask() const {
        uint8_t mask = 0;
        for (const auto &kv : states) {
            if (kv.second != ModifierState::Off) mask |= kv.first;
        }
        return mask;
    }

    uint8_t effectiveMask() const {
        return static_cast<uint8_t>(heldMask | stickyMask());
    }

    ModifierState tapRelease(uint8_t bit, double nowSec, double doubleTapWindowSec = 0.36) {
        const ModifierState cur = state(bit);
        const auto it = lastTapSec.find(bit);
        const double prev = (it == lastTapSec.end()) ? -10.0 : it->second;
        ModifierState next = ModifierState::Off;
        if (cur == ModifierState::Off) {
            next = ModifierState::OneShot;
        } else if (cur == ModifierState::OneShot && (nowSec - prev) <= doubleTapWindowSec) {
            next = ModifierState::Locked;
        } else {
            next = ModifierState::Off;
        }
        states[bit] = next;
        lastTapSec[bit] = nowSec;
        return next;
    }

    bool consumeOneShots() {
        bool changed = false;
        for (auto &kv : states) {
            if (kv.second == ModifierState::OneShot) {
                kv.second = ModifierState::Off;
                changed = true;
            }
        }
        return changed;
    }

    void clearAll() {
        heldMask = 0;
        for (auto &kv : states) kv.second = ModifierState::Off;
    }

    // 按住 Cmd 时在常用字母键右上角显示的快捷键功能副标
    static const char *cmdShortcutHint(std::string_view keyId, bool zhUI = true) {
        if (keyId == "c") return zhUI ? "复制" : "Copy";
        if (keyId == "v") return zhUI ? "粘贴" : "Paste";
        if (keyId == "x") return zhUI ? "剪切" : "Cut";
        if (keyId == "z") return zhUI ? "撤销" : "Undo";
        if (keyId == "a") return zhUI ? "全选" : "All";
        if (keyId == "s") return zhUI ? "保存" : "Save";
        if (keyId == "f") return zhUI ? "查找" : "Find";
        if (keyId == "w") return zhUI ? "关闭" : "Close";
        if (keyId == "t") return zhUI ? "新标签" : "Tab";
        if (keyId == "q") return zhUI ? "退出" : "Quit";
        return "";
    }
};

// 6KRO 硬件报告与瞬时脉冲隔离合成器
struct HidReport6Kro {
    uint8_t mods = 0;
    std::array<uint8_t, 6> keys{};
    uint8_t keyCount = 0;

    bool contains(uint8_t usage) const {
        for (uint8_t i = 0; i < keyCount; ++i) {
            if (keys[i] == usage) return true;
        }
        return false;
    }
};

class HidReportComposer {
public:
    void setHeld(uint8_t mods, const std::vector<uint8_t> &keys) {
        heldMods_ = mods;
        heldCount_ = 0;
        for (uint8_t u : keys) {
            if (u == 0 || heldCount_ >= 6) continue;
            bool dup = false;
            for (uint8_t i = 0; i < heldCount_; ++i) {
                if (heldKeys_[i] == u) {
                    dup = true;
                    break;
                }
            }
            if (!dup) heldKeys_[heldCount_++] = u;
        }
    }

    void beginPulse(uint8_t mods, uint8_t usage) {
        pulseMods_ = mods;
        pulseUsage_ = usage;
    }

    void endPulse() {
        pulseMods_ = 0;
        pulseUsage_ = 0;
    }

    void clearAll() {
        heldMods_ = 0;
        heldCount_ = 0;
        pulseMods_ = 0;
        pulseUsage_ = 0;
    }

    HidReport6Kro effectiveReport() const {
        HidReport6Kro rep;
        rep.mods = static_cast<uint8_t>(heldMods_ | pulseMods_);
        rep.keyCount = heldCount_;
        for (uint8_t i = 0; i < heldCount_; ++i) rep.keys[i] = heldKeys_[i];
        if (pulseUsage_ != 0 && !rep.contains(pulseUsage_) && rep.keyCount < 6) {
            rep.keys[rep.keyCount++] = pulseUsage_;
        }
        return rep;
    }

private:
    uint8_t heldMods_ = 0;
    std::array<uint8_t, 6> heldKeys_{};
    uint8_t heldCount_ = 0;
    uint8_t pulseMods_ = 0;
    uint8_t pulseUsage_ = 0;
};

// 引擎输出指令
enum class EngineActionKind : int {
    EmitHidKey = 0,          // 发送物理 HID 按键（含修饰键）
    EmitUnicode = 1,         // 发送 Unicode 文本（变体/全角符号/短语）
    EmitSpace = 2,
    EmitDoubleSpacePeriod = 3,
    EmitBackspace = 4,       // wordLevel=true 时发送 Option+Backspace
    EmitReturn = 5,
    EmitCursorStep = 6,      // 2D 光标步进（dx/dy + shiftSelection）
    SwitchLayer = 7,
    ToggleGlobe = 8,
    RequestDismiss = 9,
    ShowVariants = 10,
    UpdateVariantIndex = 11,
    HideVariants = 12,
    CursorTrackpadBegan = 13,
    CursorTrackpadEnded = 14,
    ModifiersChanged = 15,
    ToggleCapsLock = 16,
};

struct EngineAction {
    EngineActionKind kind = EngineActionKind::EmitHidKey;
    std::string keyId;
    uint8_t usage = 0;
    uint8_t mods = 0;
    std::string text;
    bool isFlick = false;
    bool wordLevel = false;
    int cursorDx = 0;
    int cursorDy = 0;
    bool shiftSelection = false;
    KeyLayer targetLayer = KeyLayer::Letters;
    std::vector<KeyVariant> variants;
    int variantIndex = 0;
    Rect anchorRect{};

    static EngineAction make(EngineActionKind k,
                             std::string id = {},
                             uint8_t u = 0,
                             uint8_t m = 0,
                             std::string txt = {}) {
        EngineAction a;
        a.kind = k;
        a.keyId = std::move(id);
        a.usage = u;
        a.mods = m;
        a.text = std::move(txt);
        return a;
    }
};

struct EngineConfig {
    static constexpr size_t kMaxTouches = 6;
    // Key Flicks：14–18 pt 下划，±35°（1 / tan(35°) ≈ 1.428）
    double flickPreviewDy = 9.0;
    double flickCommitDy = 15.0;
    double flickMaxDurationSec = 0.38;
    double flickMinVerticalRatio = 1.428;

    // 长按变体气泡：440 ms
    double longPressVariantSec = 0.44;
    double longPressMaxDriftPt = 10.0;
    double variantStepWidthPt = 36.0;

    // 空格 2D 光标触控板：220 ms 激活，stepX=11 pt, stepY=18 pt
    double spaceTrackpadDelaySec = 0.22;
    double trackpadStepX = 11.0;
    double trackpadStepY = 18.0;

    // 退格加速删除与左滑删词
    double backspaceRepeatInitialSec = 0.40;
    double backspaceRepeatFastSec = 0.085;
    double backspaceWordAccelSec = 1.05;
    double backspaceSwipeWordStepPt = 30.0;

    double doubleSpacePeriodMaxGapSec = 0.42;
};

class KeyStrokeEngine {
public:
    struct ActiveTouch {
        int touchId = 0;
        KeyCell cell;
        Point downPt;
        Point curPt;
        double downSec = 0.0;
        double lastMoveSec = 0.0;
        bool committed = false;
        bool cancelled = false;
        bool previewingFlick = false;
        bool showingVariants = false;
        int selectedVariantIndex = 0;
        bool usedAsChord = false;
        bool chordSliding = false;
        std::string chordSlideTargetId;
        double swipeDeleteLastX = 0.0;
        double swipeDeleteAccumX = 0.0;
        bool didSwipeDelete = false;
        double lastBackspaceRepeatSec = 0.0;
    };

    EngineConfig config;
    ModifierTracker modifiers;
    bool capsLockOn = false;
    KeyLayer currentLayer = KeyLayer::Letters;
    InputContextKind contextKind = InputContextKind::Normal;

    const std::string &typedBuffer() const { return typedBuffer_; }
    bool isCursorTrackpadActive() const { return trackpadActive_; }
    bool isTrackpadSelectionActive() const { return trackpadActive_ && trackpadShiftFingers_ > 0; }
    size_t activeTouchCount() const { return touches_.size(); }

    void setContextKind(InputContextKind ctx) {
        if (contextKind != ctx) {
            contextKind = ctx;
            if (ctx == InputContextKind::Password) {
                typedBuffer_.clear();
                lastSpaceSec_ = -10.0;
                lastWasWordChar_ = false;
            }
        }
    }

    void clearContextBuffer() {
        typedBuffer_.clear();
        lastSpaceSec_ = -10.0;
        lastWasWordChar_ = false;
    }

    void replaceTrailingWord(const std::string &replacement) {
        if (contextKind == InputContextKind::Password) return;
        const size_t n = QuickTypeEngine::trailingWordLength(typedBuffer_);
        if (n <= typedBuffer_.size()) {
            typedBuffer_.resize(typedBuffer_.size() - n);
        }
        typedBuffer_ += replacement;
        typedBuffer_.push_back(' ');
        trimBuffer();
        lastWasWordChar_ = false;
    }

    void resetAllTouches() {
        touches_.clear();
        modifiers.clearAll();
        trackpadActive_ = false;
        trackpadTouchId_ = -1;
        trackpadShiftFingers_ = 0;
        trackpadAccumX_ = 0.0;
        trackpadAccumY_ = 0.0;
    }

    // 返回当前按压中的键 ID 列表（供视图高亮层渲染）
    std::vector<std::string> pressedKeyIds() const {
        std::vector<std::string> out;
        out.reserve(touches_.size());
        for (const auto &kv : touches_) {
            const auto &t = kv.second;
            if (!t.cancelled) {
                if (t.chordSliding && !t.chordSlideTargetId.empty()) {
                    out.push_back(t.chordSlideTargetId);
                }
                out.push_back(t.cell.spec.id);
            }
        }
        return out;
    }

    static const KeyCell *hitTest(Point pt, const std::vector<KeyCell> &cells) {
        for (const auto &c : cells) {
            if (c.hitRect.contains(pt)) return &c;
        }
        const KeyCell *best = nullptr;
        double bestDist = 12.0;
        for (const auto &c : cells) {
            const double dx = std::max({c.hitRect.minX() - pt.x, 0.0, pt.x - c.hitRect.maxX()});
            const double dy = std::max({c.hitRect.minY() - pt.y, 0.0, pt.y - c.hitRect.maxY()});
            const double d = std::hypot(dx, dy);
            if (d < bestDist) {
                bestDist = d;
                best = &c;
            }
        }
        return best;
    }

    std::vector<EngineAction> touchDown(int touchId,
                                        Point pt,
                                        double nowSec,
                                        const std::vector<KeyCell> &cells) {
        std::vector<EngineAction> actions;

        // 触控板激活期间，第 2 根手指按住任意位置即进入 Shift 选区模式
        if (trackpadActive_ && touchId != trackpadTouchId_) {
            if (touches_.size() >= EngineConfig::kMaxTouches) return actions;
            ActiveTouch aux;
            aux.touchId = touchId;
            aux.downPt = pt;
            aux.curPt = pt;
            aux.downSec = nowSec;
            aux.lastMoveSec = nowSec;
            aux.committed = true;
            touches_[touchId] = aux;
            ++trackpadShiftFingers_;
            return actions;
        }

        if (touches_.count(touchId) == 0 && touches_.size() >= EngineConfig::kMaxTouches) {
            return actions;
        }

        const KeyCell *hit = hitTest(pt, cells);
        if (!hit) return actions;

        const bool newIsMod = hit->spec.isModifier();

        // 6KRO Rollover 抢先提交：第 2 指按下非修饰键时，立即按按下时间戳先后顺序提交更早尚未提交的字符/空格键
        if (!newIsMod && !touches_.empty()) {
            std::vector<int> earlierIds;
            for (const auto &kv : touches_) {
                const auto &prev = kv.second;
                if (!prev.committed && !prev.cancelled && !prev.showingVariants &&
                    !prev.cell.spec.isModifier() &&
                    prev.cell.spec.role != KeyRole::Backspace &&
                    prev.cell.spec.role != KeyRole::Enter) {
                    earlierIds.push_back(prev.touchId);
                }
            }
            std::sort(earlierIds.begin(), earlierIds.end(), [&](int a, int b) {
                return touches_[a].downSec < touches_[b].downSec;
            });
            for (int eid : earlierIds) {
                auto &prev = touches_[eid];
                prev.committed = true;
                auto emitted = commitCell(prev.cell, prev.previewingFlick, nowSec);
                actions.insert(actions.end(), emitted.begin(), emitted.end());
            }
        }

        ActiveTouch t;
        t.touchId = touchId;
        t.cell = *hit;
        t.downPt = pt;
        t.curPt = pt;
        t.downSec = nowSec;
        t.lastMoveSec = nowSec;
        t.swipeDeleteLastX = pt.x;
        t.lastBackspaceRepeatSec = nowSec;

        if (hit->spec.isModifier()) {
            t.committed = true;
            modifiers.heldMask |= hit->spec.modBit;
            actions.push_back(EngineAction::make(EngineActionKind::ModifiersChanged, hit->spec.id, 0, modifiers.effectiveMask()));
        } else {
            // 若当前有物理按住的修饰键，标记其已被物理组合使用，避免松手再触发 One-Shot
            for (auto &kv : touches_) {
                if (kv.second.cell.spec.isModifier()) {
                    kv.second.usedAsChord = true;
                }
            }
            if (hit->spec.role == KeyRole::Backspace) {
                t.committed = true;
                const uint8_t effMods = modifiers.effectiveMask();
                if ((effMods & (HidMod::kCmd | HidMod::kCtrl)) != 0) {
                    // Cmd/Ctrl + 退格为整行/快捷键删除，必须立即失效 QuickType 词缓冲（P2-03）
                    clearContextBuffer();
                    lastSpaceSec_ = -10.0;
                    lastWasWordChar_ = false;
                    EngineAction a;
                    a.kind = EngineActionKind::EmitBackspace;
                    a.keyId = hit->spec.id;
                    a.usage = HidKey::kBackspace;
                    a.mods = effMods;
                    a.wordLevel = false;
                    actions.push_back(a);
                    consumeOneShotIfNeeded(actions);
                } else {
                    actions.push_back(commitBackspace(false));
                }
            } else if (hit->spec.role == KeyRole::Arrow) {
                t.committed = true;
                clearContextBuffer();
                EngineAction a;
                a.kind = EngineActionKind::EmitHidKey;
                a.keyId = hit->spec.id;
                a.usage = hit->spec.usage;
                a.mods = modifiers.effectiveMask();
                actions.push_back(a);
                consumeOneShotIfNeeded(actions);
            } else if (hit->spec.role == KeyRole::CapsLock) {
                t.committed = true;
                capsLockOn = !capsLockOn;
                actions.push_back(EngineAction::make(EngineActionKind::ToggleCapsLock, hit->spec.id, HidKey::kCapsLock, 0));
            } else if (hit->spec.role == KeyRole::LayerSwitch) {
                t.committed = true;
                currentLayer = hit->spec.targetLayer;
                EngineAction a;
                a.kind = EngineActionKind::SwitchLayer;
                a.keyId = hit->spec.id;
                a.targetLayer = currentLayer;
                actions.push_back(a);
            }
        }

        touches_[touchId] = t;
        return actions;
    }

    std::vector<EngineAction> touchMove(int touchId,
                                        Point pt,
                                        double nowSec,
                                        const std::vector<KeyCell> &cells) {
        std::vector<EngineAction> actions;
        auto it = touches_.find(touchId);
        if (it == touches_.end()) {
            // 极速连击漏 .began 补帧
            return touchDown(touchId, pt, nowSec, cells);
        }

        ActiveTouch &t = it->second;
        const double prevX = t.curPt.x;
        const double prevY = t.curPt.y;
        const double dtMove = std::max(0.004, nowSec - t.lastMoveSec);
        t.curPt = pt;
        t.lastMoveSec = nowSec;

        // 1. 空格 2D 光标触控板移动（stepX=11pt, stepY=18pt，带速度增益，第 2 指按住即 Shift 选区）
        if (trackpadActive_ && touchId == trackpadTouchId_) {
            const double dx = pt.x - prevX;
            const double dy = pt.y - prevY;
            const double speed = std::hypot(dx, dy) / dtMove;  // pt/s
            const double gain = std::clamp(1.0 + (speed - 140.0) / 500.0, 1.0, 2.5);
            trackpadAccumX_ += dx * gain;
            trackpadAccumY_ += dy * gain;

            int stepXCount = 0;
            int stepYCount = 0;
            while (trackpadAccumX_ >= config.trackpadStepX) {
                trackpadAccumX_ -= config.trackpadStepX;
                ++stepXCount;
            }
            while (trackpadAccumX_ <= -config.trackpadStepX) {
                trackpadAccumX_ += config.trackpadStepX;
                --stepXCount;
            }
            while (trackpadAccumY_ >= config.trackpadStepY) {
                trackpadAccumY_ -= config.trackpadStepY;
                ++stepYCount;
            }
            while (trackpadAccumY_ <= -config.trackpadStepY) {
                trackpadAccumY_ += config.trackpadStepY;
                --stepYCount;
            }
            if (stepXCount != 0 || stepYCount != 0) {
                EngineAction a;
                a.kind = EngineActionKind::EmitCursorStep;
                a.cursorDx = stepXCount;
                a.cursorDy = stepYCount;
                a.shiftSelection = (trackpadShiftFingers_ > 0);
                actions.push_back(a);
            }
            return actions;
        }

        // 2. 长按变体气泡横滑选择
        if (t.showingVariants) {
            const int count = static_cast<int>(t.cell.spec.variants.size());
            if (count > 0) {
                const double dx = pt.x - t.downPt.x;
                const int offset = static_cast<int>(std::floor((dx + config.variantStepWidthPt * 0.5) / config.variantStepWidthPt));
                const int idx = std::clamp(offset, 0, count - 1);
                if (idx != t.selectedVariantIndex) {
                    t.selectedVariantIndex = idx;
                    EngineAction a;
                    a.kind = EngineActionKind::UpdateVariantIndex;
                    a.keyId = t.cell.spec.id;
                    a.variants = t.cell.spec.variants;
                    a.variantIndex = idx;
                    a.anchorRect = t.cell.visualRect;
                    actions.push_back(a);
                }
            }
            return actions;
        }

        // 3. Chord Slide：按住修饰键直接滑向目标字符键，记录目标并在抬手触发组合快捷键
        if (t.cell.spec.isModifier() && !t.cancelled) {
            const double dist = std::hypot(pt.x - t.downPt.x, pt.y - t.downPt.y);
            if (dist >= 20.0) {
                const KeyCell *over = hitTest(pt, cells);
                if (over && over->spec.role == KeyRole::Character) {
                    t.chordSliding = true;
                    t.usedAsChord = true;
                    t.chordSlideTargetId = over->spec.id;
                } else {
                    t.chordSlideTargetId.clear();
                }
            }
            return actions;
        }

        // 4. 退格左滑整词删除（Option+Backspace；密码框降级单字符）
        if (t.cell.spec.role == KeyRole::Backspace && !t.cancelled) {
            const double advance = t.swipeDeleteLastX - pt.x;
            t.swipeDeleteLastX = std::min(t.swipeDeleteLastX, pt.x);
            if (advance > 0.0 && std::abs(pt.y - t.downPt.y) < 38.0) {
                t.swipeDeleteAccumX += advance;
                while (t.swipeDeleteAccumX >= config.backspaceSwipeWordStepPt) {
                    t.swipeDeleteAccumX -= config.backspaceSwipeWordStepPt;
                    t.didSwipeDelete = true;
                    const bool wordLvl = (contextKind != InputContextKind::Password);
                    actions.push_back(commitBackspace(wordLvl));
                }
            }
            return actions;
        }

        // 5. Key Flicks 下划检测（14–18 pt，±35°）
        if (!t.committed && !t.cancelled && t.cell.spec.hasFlick()) {
            const double dx = pt.x - t.downPt.x;
            const double dy = pt.y - t.downPt.y;
            const double dt = nowSec - t.downSec;
            const bool angleOk = dy >= std::abs(dx) * config.flickMinVerticalRatio;
            if (dy >= config.flickCommitDy && angleOk && dt <= config.flickMaxDurationSec) {
                t.previewingFlick = true;
                t.committed = true;
                auto emitted = commitCell(t.cell, true, nowSec);
                actions.insert(actions.end(), emitted.begin(), emitted.end());
            } else if (dy >= config.flickPreviewDy && dy >= std::abs(dx) * (config.flickMinVerticalRatio * 0.85)) {
                t.previewingFlick = true;
            } else if (dy < config.flickPreviewDy - 2.0) {
                t.previewingFlick = false;
            }
        }

        return actions;
    }

    // 定时器轮询：驱动 220ms 空格触控板激活、440ms 长按变体气泡、退格加速连删
    std::vector<EngineAction> tick(double nowSec) {
        std::vector<EngineAction> actions;
        for (auto &kv : touches_) {
            ActiveTouch &t = kv.second;
            if (t.cancelled) continue;

            const double heldSec = nowSec - t.downSec;
            const double drift = std::hypot(t.curPt.x - t.downPt.x, t.curPt.y - t.downPt.y);

            // 1. 空格 220 ms 静止长按 -> 激活 2D 光标触控板（立即清空旧词缓冲防止移光标后误删）
            if (!trackpadActive_ && !t.committed && t.cell.spec.role == KeyRole::Space &&
                heldSec >= config.spaceTrackpadDelaySec && drift <= 16.0) {
                trackpadActive_ = true;
                trackpadTouchId_ = t.touchId;
                trackpadShiftFingers_ = 0;
                trackpadAccumX_ = 0.0;
                trackpadAccumY_ = 0.0;
                t.committed = true;
                clearContextBuffer();
                actions.push_back(EngineAction::make(EngineActionKind::CursorTrackpadBegan, t.cell.spec.id));
                continue;
            }

            // 2. 主键 440 ms 静止长按 -> 弹出变体选择条
            if (!t.committed && !t.showingVariants && !t.cell.spec.variants.empty() &&
                heldSec >= config.longPressVariantSec && drift <= config.longPressMaxDriftPt) {
                t.showingVariants = true;
                t.selectedVariantIndex = 0;
                EngineAction a;
                a.kind = EngineActionKind::ShowVariants;
                a.keyId = t.cell.spec.id;
                a.variants = t.cell.spec.variants;
                a.variantIndex = 0;
                a.anchorRect = t.cell.visualRect;
                actions.push_back(a);
                continue;
            }

            // 3. 退格按住加速连续删除（1.05s 后升级整词删除）
            if (t.cell.spec.role == KeyRole::Backspace && !t.didSwipeDelete &&
                heldSec >= config.backspaceRepeatInitialSec) {
                const bool wordLvl = (contextKind != InputContextKind::Password) &&
                                     (heldSec >= config.backspaceWordAccelSec);
                const double interval = wordLvl ? 0.14 : config.backspaceRepeatFastSec;
                if ((nowSec - t.lastBackspaceRepeatSec) >= interval) {
                    t.lastBackspaceRepeatSec = nowSec;
                    actions.push_back(commitBackspace(wordLvl));
                }
            }
        }
        return actions;
    }

    std::vector<EngineAction> touchUp(int touchId,
                                      Point pt,
                                      double nowSec,
                                      const std::vector<KeyCell> &cells) {
        std::vector<EngineAction> actions;
        auto it = touches_.find(touchId);
        if (it == touches_.end()) return actions;

        ActiveTouch t = it->second;
        touches_.erase(it);

        // 触控板辅助选区指松手
        if (trackpadActive_ && touchId != trackpadTouchId_) {
            if (trackpadShiftFingers_ > 0) --trackpadShiftFingers_;
            return actions;
        }
        // 触控板主指松手
        if (trackpadActive_ && touchId == trackpadTouchId_) {
            trackpadActive_ = false;
            trackpadTouchId_ = -1;
            trackpadShiftFingers_ = 0;
            trackpadAccumX_ = 0.0;
            trackpadAccumY_ = 0.0;
            actions.push_back(EngineAction::make(EngineActionKind::CursorTrackpadEnded, t.cell.spec.id));
            return actions;
        }

        // 变体条选定上屏
        if (t.showingVariants) {
            const int count = static_cast<int>(t.cell.spec.variants.size());
            if (count > 0) {
                const auto &var = t.cell.spec.variants[static_cast<size_t>(std::clamp(t.selectedVariantIndex, 0, count - 1))];
                EngineAction emit;
                if (var.usage != 0) {
                    emit.kind = EngineActionKind::EmitHidKey;
                    emit.usage = var.usage;
                    emit.mods = var.mods;
                    emit.text = var.display;
                } else {
                    emit.kind = EngineActionKind::EmitUnicode;
                    emit.text = var.unicodeText.empty() ? var.display : var.unicodeText;
                }
                emit.keyId = t.cell.spec.id;
                actions.push_back(emit);
                if (contextKind != InputContextKind::Password) {
                    typedBuffer_ += emit.text;
                    trimBuffer();
                }
            }
            actions.push_back(EngineAction::make(EngineActionKind::HideVariants, t.cell.spec.id));
            consumeOneShotIfNeeded(actions);
            return actions;
        }

        // 修饰键松手（物理组合 / Chord Slide / 单击 One-Shot / 双击 Locked）
        if (t.cell.spec.isModifier()) {
            const uint8_t bit = t.cell.spec.modBit;
            if (t.chordSliding && !t.chordSlideTargetId.empty()) {
                for (const auto &c : cells) {
                    if (c.spec.id == t.chordSlideTargetId) {
                        EngineAction a;
                        a.kind = EngineActionKind::EmitHidKey;
                        a.keyId = c.spec.id;
                        a.usage = c.spec.usage;
                        a.mods = static_cast<uint8_t>(modifiers.effectiveMask() | bit);
                        a.text = c.spec.label;
                        if ((a.mods & (HidMod::kCmd | HidMod::kCtrl)) != 0) {
                            clearContextBuffer();
                        }
                        actions.push_back(a);
                        break;
                    }
                }
            }
            recomputeHeldModifierMask();
            if (!t.usedAsChord && !t.chordSliding) {
                modifiers.tapRelease(bit, nowSec);
            }
            actions.push_back(EngineAction::make(EngineActionKind::ModifiersChanged, t.cell.spec.id, 0, modifiers.effectiveMask()));
            return actions;
        }

        if (t.committed || t.cancelled) return actions;

        const double dx = pt.x - t.downPt.x;
        const double dy = pt.y - t.downPt.y;
        const double dist = std::hypot(dx, dy);
        const double dt = nowSec - t.downSec;

        const bool isFlick = t.cell.spec.hasFlick() &&
                             (dy >= config.flickCommitDy || (t.previewingFlick && dy >= config.flickPreviewDy + 3.0)) &&
                             dy >= std::abs(dx) * (config.flickMinVerticalRatio * 0.85) &&
                             dt <= config.flickMaxDurationSec + 0.14;

        if (!isFlick && t.cell.spec.role != KeyRole::Space && dist > 82.0) {
            return actions;  // 滑离键帽太远取消提交
        }

        auto emitted = commitCell(t.cell, isFlick, nowSec);
        actions.insert(actions.end(), emitted.begin(), emitted.end());
        return actions;
    }

    std::vector<EngineAction> touchCancel(int touchId) {
        std::vector<EngineAction> actions;
        auto it = touches_.find(touchId);
        if (it == touches_.end()) return actions;
        const bool wasMod = it->second.cell.spec.isModifier();
        const bool wasVar = it->second.showingVariants;
        touches_.erase(it);

        if (trackpadActive_ && touchId == trackpadTouchId_) {
            trackpadActive_ = false;
            trackpadTouchId_ = -1;
            trackpadShiftFingers_ = 0;
            actions.push_back(EngineAction::make(EngineActionKind::CursorTrackpadEnded));
        } else if (trackpadActive_ && trackpadShiftFingers_ > 0) {
            --trackpadShiftFingers_;
        }
        if (wasVar) {
            actions.push_back(EngineAction::make(EngineActionKind::HideVariants));
        }
        if (wasMod) {
            recomputeHeldModifierMask();
            actions.push_back(EngineAction::make(EngineActionKind::ModifiersChanged, "", 0, modifiers.effectiveMask()));
        }
        return actions;
    }

private:
    std::unordered_map<int, ActiveTouch> touches_;
    std::string typedBuffer_;
    double lastSpaceSec_ = -10.0;
    bool lastWasWordChar_ = false;

    bool trackpadActive_ = false;
    int trackpadTouchId_ = -1;
    int trackpadShiftFingers_ = 0;
    double trackpadAccumX_ = 0.0;
    double trackpadAccumY_ = 0.0;

    void recomputeHeldModifierMask() {
        uint8_t mask = 0;
        for (const auto &kv : touches_) {
            if (kv.second.cell.spec.isModifier()) {
                mask |= kv.second.cell.spec.modBit;
            }
        }
        modifiers.heldMask = mask;
    }

    void trimBuffer() {
        if (typedBuffer_.size() > 96) {
            typedBuffer_.erase(0, typedBuffer_.size() - 96);
        }
    }

    void consumeOneShotIfNeeded(std::vector<EngineAction> &actions) {
        if (modifiers.consumeOneShots()) {
            actions.push_back(EngineAction::make(EngineActionKind::ModifiersChanged, "", 0, modifiers.effectiveMask()));
        }
    }

    EngineAction commitBackspace(bool wordLevel) {
        if (wordLevel) {
            while (!typedBuffer_.empty() && typedBuffer_.back() == ' ') typedBuffer_.pop_back();
            while (!typedBuffer_.empty() && typedBuffer_.back() != ' ' && typedBuffer_.back() != '\n') {
                typedBuffer_.pop_back();
            }
        } else if (!typedBuffer_.empty()) {
            typedBuffer_.pop_back();
        }
        lastWasWordChar_ = !typedBuffer_.empty() &&
                           std::isalnum(static_cast<unsigned char>(typedBuffer_.back())) != 0;

        EngineAction a;
        a.kind = EngineActionKind::EmitBackspace;
        a.keyId = "bs";
        a.usage = HidKey::kBackspace;
        a.mods = wordLevel ? HidMod::kOpt : 0;
        a.wordLevel = wordLevel;
        return a;
    }

    static bool isBufferInvalidatingUsage(uint8_t usage) {
        switch (usage) {
            case HidKey::kEscape:
            case HidKey::kTab:
            case HidKey::kHome:
            case HidKey::kPageUp:
            case HidKey::kForwardDelete:
            case HidKey::kEnd:
            case HidKey::kPageDown:
            case HidKey::kRightArrow:
            case HidKey::kLeftArrow:
            case HidKey::kDownArrow:
            case HidKey::kUpArrow:
                return true;
            default:
                return false;
        }
    }

    std::vector<EngineAction> commitCell(const KeyCell &cell, bool isFlick, double nowSec) {
        std::vector<EngineAction> actions;
        const auto &sp = cell.spec;

        if (sp.role == KeyRole::Globe) {
            clearContextBuffer();
            actions.push_back(EngineAction::make(EngineActionKind::ToggleGlobe, sp.id));
            return actions;
        }
        if (sp.role == KeyRole::Dismiss) {
            actions.push_back(EngineAction::make(EngineActionKind::RequestDismiss, sp.id));
            return actions;
        }
        if (sp.role == KeyRole::Tab) {
            clearContextBuffer();
            actions.push_back(EngineAction::make(EngineActionKind::EmitHidKey, sp.id, HidKey::kTab, modifiers.effectiveMask()));
            consumeOneShotIfNeeded(actions);
            return actions;
        }
        if (sp.role == KeyRole::Space) {
            const uint8_t effMods = modifiers.effectiveMask();
            if ((effMods & (HidMod::kCmd | HidMod::kCtrl)) != 0) {
                // Cmd/Ctrl + 空格（如 Spotlight / 输入源切换）立即失效词缓冲并跳过双空格句号（P2-03）
                clearContextBuffer();
                lastSpaceSec_ = -10.0;
                lastWasWordChar_ = false;
                actions.push_back(EngineAction::make(EngineActionKind::EmitSpace, sp.id, HidKey::kSpace, effMods, " "));
                consumeOneShotIfNeeded(actions);
                return actions;
            }
            if (QuickTypeEngine::shouldConvertDoubleSpaceToPeriod(
                    typedBuffer_, nowSec - lastSpaceSec_, lastWasWordChar_, contextKind,
                    config.doubleSpacePeriodMaxGapSec)) {
                if (!typedBuffer_.empty()) typedBuffer_.pop_back();
                typedBuffer_ += ". ";
                lastSpaceSec_ = -10.0;
                lastWasWordChar_ = false;
                actions.push_back(EngineAction::make(EngineActionKind::EmitDoubleSpacePeriod, sp.id, HidKey::kSpace, 0, ". "));
                if (QuickTypeEngine::shouldAutoCapitalize(typedBuffer_, contextKind)) {
                    modifiers.setState(HidMod::kShift, ModifierState::OneShot);
                    actions.push_back(EngineAction::make(EngineActionKind::ModifiersChanged, "lshift", 0, modifiers.effectiveMask()));
                }
                trimBuffer();
            } else {
                if (contextKind != InputContextKind::Password) typedBuffer_.push_back(' ');
                lastSpaceSec_ = nowSec;
                actions.push_back(EngineAction::make(EngineActionKind::EmitSpace, sp.id, HidKey::kSpace, effMods, " "));
                if (currentLayer != KeyLayer::Letters) {
                    currentLayer = KeyLayer::Letters;
                    EngineAction sw;
                    sw.kind = EngineActionKind::SwitchLayer;
                    sw.targetLayer = KeyLayer::Letters;
                    actions.push_back(sw);
                }
                trimBuffer();
                consumeOneShotIfNeeded(actions);
            }
            return actions;
        }
        if (sp.role == KeyRole::Enter) {
            const uint8_t effMods = modifiers.effectiveMask();
            if ((effMods & (HidMod::kCmd | HidMod::kCtrl)) != 0) {
                // Cmd/Ctrl + 回车（如提交/发送消息）立即失效词缓冲并跳过自动大写（P2-03）
                clearContextBuffer();
                lastSpaceSec_ = -10.0;
                lastWasWordChar_ = false;
                actions.push_back(EngineAction::make(EngineActionKind::EmitReturn, sp.id, HidKey::kEnter, effMods));
                consumeOneShotIfNeeded(actions);
                return actions;
            }
            if (contextKind != InputContextKind::Password) typedBuffer_.push_back('\n');
            lastWasWordChar_ = false;
            lastSpaceSec_ = -10.0;
            actions.push_back(EngineAction::make(EngineActionKind::EmitReturn, sp.id, HidKey::kEnter, effMods));
            if (QuickTypeEngine::shouldAutoCapitalize(typedBuffer_, contextKind)) {
                modifiers.setState(HidMod::kShift, ModifierState::OneShot);
                actions.push_back(EngineAction::make(EngineActionKind::ModifiersChanged, "lshift", 0, modifiers.effectiveMask()));
            }
            trimBuffer();
            return actions;
        }

        // Key Flick 副标提交
        if (isFlick && sp.hasFlick()) {
            EngineAction a;
            a.keyId = sp.id;
            a.isFlick = true;
            if (sp.flickUsage != 0) {
                a.kind = EngineActionKind::EmitHidKey;
                a.usage = sp.flickUsage;
                a.mods = sp.flickShift ? HidMod::kShift : 0;
                a.text = sp.flickLabel;
            } else {
                a.kind = EngineActionKind::EmitUnicode;
                a.text = sp.flickUnicode.empty() ? sp.flickLabel : sp.flickUnicode;
            }
            if (contextKind != InputContextKind::Password) {
                typedBuffer_ += a.text;
                trimBuffer();
            }
            lastWasWordChar_ = !a.text.empty() && std::isalnum(static_cast<unsigned char>(a.text[0])) != 0;
            lastSpaceSec_ = -10.0;
            actions.push_back(a);
            consumeOneShotIfNeeded(actions);
            return actions;
        }

        // 普通字符键提交
        const uint8_t effMods = modifiers.effectiveMask();
        const bool shiftActive = (effMods & HidMod::kShift) != 0;
        const uint8_t finalMods = static_cast<uint8_t>(effMods | (sp.primaryShift ? HidMod::kShift : 0));
        const bool upperGlyph = shiftActive || (capsLockOn && sp.isLetter());
        const std::string emittedText = upperGlyph && !sp.shiftedLabel.empty() ? sp.shiftedLabel : sp.label;

        EngineAction a;
        a.keyId = sp.id;
        a.usage = sp.usage;
        a.mods = finalMods;
        a.text = emittedText;
        a.kind = (sp.usage != 0) ? EngineActionKind::EmitHidKey : EngineActionKind::EmitUnicode;
        actions.push_back(a);

        // 仅非 Cmd/Ctrl 快捷键且非导航定位键时计入输入上下文缓冲；否则立刻清空旧词缓冲防止跨位误删
        if ((effMods & (HidMod::kCmd | HidMod::kCtrl)) != 0 || isBufferInvalidatingUsage(sp.usage)) {
            clearContextBuffer();
        } else if (contextKind != InputContextKind::Password) {
            typedBuffer_ += emittedText;
            trimBuffer();
            lastWasWordChar_ = sp.isLetter() ||
                               (!emittedText.empty() && std::isdigit(static_cast<unsigned char>(emittedText[0])) != 0);
        } else {
            lastWasWordChar_ = false;
        }
        lastSpaceSec_ = -10.0;
        consumeOneShotIfNeeded(actions);
        return actions;
    }
};

}  // namespace pad::osk
