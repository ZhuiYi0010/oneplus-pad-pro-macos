// SPDX-License-Identifier: BSD-2-Clause-Patent
// 一加平板 Pro（OPD2404）Liquid Glass 虚拟键盘三层键表、四套形态精调布局、
// Key Flicks 副标、长按重音/全角标点变体表与 6 大输入框上下文顶栏规划（纯 C++17，零 Emoji）。
#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

#include "PadKbdGeometry.h"

namespace pad::osk {

// 标准 USB HID Usage Page 0x07 修饰键位图与常用键码
namespace HidMod {
inline constexpr uint8_t kCtrl = 0x01;
inline constexpr uint8_t kShift = 0x02;
inline constexpr uint8_t kOpt = 0x04;
inline constexpr uint8_t kCmd = 0x08;
}  // namespace HidMod

namespace HidKey {
inline constexpr uint8_t kA = 0x04;
inline constexpr uint8_t kB = 0x05;
inline constexpr uint8_t kC = 0x06;
inline constexpr uint8_t kD = 0x07;
inline constexpr uint8_t kE = 0x08;
inline constexpr uint8_t kF = 0x09;
inline constexpr uint8_t kG = 0x0A;
inline constexpr uint8_t kH = 0x0B;
inline constexpr uint8_t kI = 0x0C;
inline constexpr uint8_t kJ = 0x0D;
inline constexpr uint8_t kK = 0x0E;
inline constexpr uint8_t kL = 0x0F;
inline constexpr uint8_t kM = 0x10;
inline constexpr uint8_t kN = 0x11;
inline constexpr uint8_t kO = 0x12;
inline constexpr uint8_t kP = 0x13;
inline constexpr uint8_t kQ = 0x14;
inline constexpr uint8_t kR = 0x15;
inline constexpr uint8_t kS = 0x16;
inline constexpr uint8_t kT = 0x17;
inline constexpr uint8_t kU = 0x18;
inline constexpr uint8_t kV = 0x19;
inline constexpr uint8_t kW = 0x1A;
inline constexpr uint8_t kX = 0x1B;
inline constexpr uint8_t kY = 0x1C;
inline constexpr uint8_t kZ = 0x1D;

inline constexpr uint8_t kNum1 = 0x1E;
inline constexpr uint8_t kNum2 = 0x1F;
inline constexpr uint8_t kNum3 = 0x20;
inline constexpr uint8_t kNum4 = 0x21;
inline constexpr uint8_t kNum5 = 0x22;
inline constexpr uint8_t kNum6 = 0x23;
inline constexpr uint8_t kNum7 = 0x24;
inline constexpr uint8_t kNum8 = 0x25;
inline constexpr uint8_t kNum9 = 0x26;
inline constexpr uint8_t kNum0 = 0x27;

inline constexpr uint8_t kEnter = 0x28;
inline constexpr uint8_t kEscape = 0x29;
inline constexpr uint8_t kBackspace = 0x2A;
inline constexpr uint8_t kTab = 0x2B;
inline constexpr uint8_t kSpace = 0x2C;
inline constexpr uint8_t kMinus = 0x2D;
inline constexpr uint8_t kEqual = 0x2E;
inline constexpr uint8_t kLBracket = 0x2F;
inline constexpr uint8_t kRBracket = 0x30;
inline constexpr uint8_t kBackslash = 0x31;
inline constexpr uint8_t kSemicolon = 0x33;
inline constexpr uint8_t kQuote = 0x34;
inline constexpr uint8_t kGrave = 0x35;
inline constexpr uint8_t kComma = 0x36;
inline constexpr uint8_t kPeriod = 0x37;
inline constexpr uint8_t kSlash = 0x38;
inline constexpr uint8_t kCapsLock = 0x39;

inline constexpr uint8_t kF1 = 0x3A;
inline constexpr uint8_t kF12 = 0x45;
inline constexpr uint8_t kHome = 0x4A;
inline constexpr uint8_t kPageUp = 0x4B;
inline constexpr uint8_t kForwardDelete = 0x4C;
inline constexpr uint8_t kEnd = 0x4D;
inline constexpr uint8_t kPageDown = 0x4E;
inline constexpr uint8_t kRightArrow = 0x4F;
inline constexpr uint8_t kLeftArrow = 0x50;
inline constexpr uint8_t kDownArrow = 0x51;
inline constexpr uint8_t kUpArrow = 0x52;
}  // namespace HidKey

enum class KeyLayer : int {
    Letters = 0,
    Numbers = 1,
    Symbols = 2,
};

// 6 大输入框上下文模式
enum class InputContextKind : int {
    Normal = 0,
    Password = 1,
    URL = 2,
    Email = 3,
    Terminal = 4,
    CJK = 5,
};

enum class KeyRole : int {
    Character = 0,
    Modifier = 1,
    CapsLock = 2,
    Backspace = 3,
    Enter = 4,
    Tab = 5,
    Space = 6,
    Globe = 7,
    Dismiss = 8,
    LayerSwitch = 9,
    Arrow = 10,
    Combo = 11,
    LiteralText = 12,
};

enum class KeyStyle : int {
    Standard = 0,
    Function = 1,
    Accent = 2,
    Spacebar = 3,
};

struct KeyVariant {
    std::string display;
    uint8_t usage = 0;       // 非零时走物理 HID；零时走 Unicode 注入
    uint8_t mods = 0;
    std::string unicodeText;
};

struct KeySpec {
    std::string id;
    KeyRole role = KeyRole::Character;
    KeyStyle style = KeyStyle::Standard;
    double weight = 1.0;

    uint8_t usage = 0;
    bool primaryShift = false;
    uint8_t modBit = 0;
    KeyLayer targetLayer = KeyLayer::Letters;

    std::string label;
    std::string shiftedLabel;
    std::string flickLabel;
    uint8_t flickUsage = 0;
    bool flickShift = false;
    std::string flickUnicode;

    std::string sfSymbol;
    std::vector<KeyVariant> variants;

    bool isLetter() const {
        return role == KeyRole::Character && label.size() == 1 &&
               label[0] >= 'a' && label[0] <= 'z';
    }
    bool isShift() const { return role == KeyRole::Modifier && modBit == HidMod::kShift; }
    bool isModifier() const { return role == KeyRole::Modifier; }
    bool hasFlick() const { return !flickLabel.empty(); }
};

struct KeyCell {
    KeySpec spec;
    Rect visualRect;
    Rect hitRect;
    int row = 0;
    int col = 0;
};

// 顶栏动作定义
enum class TopBarActionKind : int {
    Spacer = 0,
    QuickTypeCandidate = 1,
    Combo = 2,
    Literal = 3,
    ClearField = 4,
    ToggleFnRow = 5,
    TogglePresentation = 6,
    ToggleLandscapeStyle = 7,
    DismissKeyboard = 8,
    StatusBadge = 9,
};

struct TopBarItem {
    std::string id;
    std::string title;
    std::string sfSymbol;
    TopBarActionKind kind = TopBarActionKind::Spacer;
    uint8_t mods = 0;
    uint8_t usage = 0;
    std::string payload;
    bool emphasized = false;
    bool flexible = false;
    double minWidth = 40.0;
};

struct ContextReturnMeta {
    const char *zhTitle;
    const char *enTitle;
    const char *sfSymbol;
    bool accentStyle;
};

class LayoutBuilder {
public:
    static ContextReturnMeta returnMeta(InputContextKind ctx) {
        switch (ctx) {
            case InputContextKind::URL:
                return {"前往", "Go", "arrow.right", true};
            case InputContextKind::Email:
                return {"完成", "Done", "checkmark", true};
            case InputContextKind::Password:
                return {"完成", "Done", "checkmark", true};
            case InputContextKind::Terminal:
                return {"执行", "Return", "return", false};
            case InputContextKind::CJK:
                return {"确认", "Return", "return", false};
            case InputContextKind::Normal:
            default:
                return {"换行", "Return", "return", false};
        }
    }

    // 长按重音与中文全角标点变体表
    static std::vector<KeyVariant> variantsForKey(std::string_view key, bool uppercase = false) {
        auto u = [](const char *s) -> KeyVariant { return {s, 0, 0, s}; };
        auto h = [](const char *s, uint8_t usage, uint8_t mods) -> KeyVariant { return {s, usage, mods, ""}; };

        if (key == "a") {
            return uppercase ? std::vector<KeyVariant>{u("A"), u("Á"), u("À"), u("Â"), u("Ä"), u("Ā"), u("Ã"), u("Å")}
                             : std::vector<KeyVariant>{u("a"), u("á"), u("à"), u("â"), u("ä"), u("ā"), u("ã"), u("å")};
        }
        if (key == "e") {
            return uppercase ? std::vector<KeyVariant>{u("E"), u("É"), u("È"), u("Ê"), u("Ë"), u("Ē")}
                             : std::vector<KeyVariant>{u("e"), u("é"), u("è"), u("ê"), u("ë"), u("ē")};
        }
        if (key == "i") {
            return uppercase ? std::vector<KeyVariant>{u("I"), u("Í"), u("Ì"), u("Î"), u("Ï"), u("Ī")}
                             : std::vector<KeyVariant>{u("i"), u("í"), u("ì"), u("î"), u("ï"), u("ī")};
        }
        if (key == "o") {
            return uppercase ? std::vector<KeyVariant>{u("O"), u("Ó"), u("Ò"), u("Ô"), u("Ö"), u("Ō"), u("Õ"), u("Ø")}
                             : std::vector<KeyVariant>{u("o"), u("ó"), u("ò"), u("ô"), u("ö"), u("ō"), u("õ"), u("ø")};
        }
        if (key == "u") {
            return uppercase ? std::vector<KeyVariant>{u("U"), u("Ú"), u("Ù"), u("Û"), u("Ü"), u("Ū")}
                             : std::vector<KeyVariant>{u("u"), u("ú"), u("ù"), u("û"), u("ü"), u("ū")};
        }
        if (key == "c") {
            return uppercase ? std::vector<KeyVariant>{u("C"), u("Ç"), u("Ć"), u("Č")}
                             : std::vector<KeyVariant>{u("c"), u("ç"), u("ć"), u("č")};
        }
        if (key == "n") {
            return uppercase ? std::vector<KeyVariant>{u("N"), u("Ñ"), u("Ń")}
                             : std::vector<KeyVariant>{u("n"), u("ñ"), u("ń")};
        }
        if (key == "s") {
            return uppercase ? std::vector<KeyVariant>{u("S"), u("Ś"), u("Š")}
                             : std::vector<KeyVariant>{u("s"), u("ß"), u("ś"), u("š")};
        }
        if (key == "y") {
            return uppercase ? std::vector<KeyVariant>{u("Y"), u("Ý"), u("Ÿ")}
                             : std::vector<KeyVariant>{u("y"), u("ý"), u("ÿ")};
        }
        if (key == "z") {
            return uppercase ? std::vector<KeyVariant>{u("Z"), u("Ź"), u("Ž")}
                             : std::vector<KeyVariant>{u("z"), u("ź"), u("ž")};
        }
        if (key == "," || key == "，") {
            return {u("，"), u("、"), h(";", HidKey::kSemicolon, 0), h(",", HidKey::kComma, 0)};
        }
        if (key == "." || key == "。") {
            return {u("。"), u("…"), h(":", HidKey::kSemicolon, HidMod::kShift), h(".", HidKey::kPeriod, 0), u(".com")};
        }
        if (key == "?" || key == "？") {
            return {u("？"), h("!", HidKey::kNum1, HidMod::kShift), u("！"), h("?", HidKey::kSlash, HidMod::kShift)};
        }
        if (key == "!" || key == "！") {
            return {u("！"), h("?", HidKey::kSlash, HidMod::kShift), u("？"), h("!", HidKey::kNum1, HidMod::kShift)};
        }
        if (key == "-" || key == "—") {
            return {h("-", HidKey::kMinus, 0), u("—"), u("–"), h("_", HidKey::kMinus, HidMod::kShift)};
        }
        if (key == "$" || key == "¥") {
            return {u("¥"), h("$", HidKey::kNum4, HidMod::kShift), u("€"), u("£")};
        }
        return {};
    }

    // 生成四套形态 × 三层主键盘行定义
    static std::vector<std::vector<KeySpec>> buildMainRows(PresentationMode mode,
                                                           LandscapeStyle landscapeStyle,
                                                           KeyLayer layer,
                                                           InputContextKind context,
                                                           bool isChinese) {
        const bool isFloating = (mode == PresentationMode::Floating);
        const bool isPortrait = (mode == PresentationMode::Portrait);
        const bool isPro = (mode == PresentationMode::Docked && landscapeStyle == LandscapeStyle::Pro);

        if (isFloating && layer != KeyLayer::Letters) {
            return buildFloatingSymbolRows(layer, isChinese, context);
        }

        switch (layer) {
            case KeyLayer::Letters:
                return buildLetterRows(isFloating, isPortrait, isPro, isChinese, context);
            case KeyLayer::Numbers:
                return buildNumberRows(isFloating, isPortrait, isPro, isChinese, context);
            case KeyLayer::Symbols:
                return buildSymbolRows(isFloating, isPortrait, isPro, isChinese, context);
        }
        return {};
    }

    // 将行键表排布为具体 KeyCell（使用键面内部 top-left 坐标系）
    static std::vector<KeyCell> layoutKeyCells(const std::vector<std::vector<KeySpec>> &rows,
                                               const Rect &keyplaneRect,
                                               bool isFloating) {
        std::vector<KeyCell> cells;
        if (rows.empty() || keyplaneRect.isEmpty()) return cells;

        const double padX = isFloating ? 5.0 : 8.0;
        const double padY = isFloating ? 4.0 : 6.0;
        const double gapX = isFloating ? 4.0 : 6.0;
        const double gapY = isFloating ? 5.0 : 7.0;

        const int rowCount = static_cast<int>(rows.size());
        const double innerW = std::max(1.0, keyplaneRect.width - padX * 2.0);
        const double innerH = std::max(1.0, keyplaneRect.height - padY * 2.0);
        const double rowH = (innerH - gapY * (rowCount - 1)) / static_cast<double>(rowCount);

        for (int r = 0; r < rowCount; ++r) {
            const auto &row = rows[static_cast<size_t>(r)];
            if (row.empty()) continue;

            double totalWeight = 0.0;
            for (const auto &k : row) totalWeight += std::max(0.2, k.weight);
            const int colCount = static_cast<int>(row.size());

            // 行内居中缩进（如字母第 2 行 A..L 9 键自然略微内收，悬浮紧凑与无左侧键时贴合 iPadOS 手感）
            double rowStartX = keyplaneRect.x + padX;
            double rowAvailW = innerW;
            if (isFloating && r == 1 && colCount == 9) {
                const double indent = innerW * 0.05;
                rowStartX += indent;
                rowAvailW -= indent * 2.0;
            }

            const double usableW = std::max(1.0, rowAvailW - gapX * (colCount - 1));
            const double y = keyplaneRect.y + padY + r * (rowH + gapY);
            double x = rowStartX;

            for (int c = 0; c < colCount; ++c) {
                const auto &spec = row[static_cast<size_t>(c)];
                const double w = usableW * (std::max(0.2, spec.weight) / totalWeight);
                const Rect vis{std::round(x), std::round(y), std::max(4.0, std::round(w)), std::max(4.0, std::round(rowH))};
                // 命中框无缝向外扩张半个间隙，消除缝隙漏点
                const Rect hit{
                    (c == 0) ? keyplaneRect.x : (x - gapX * 0.5),
                    (r == 0) ? keyplaneRect.y : (y - gapY * 0.5),
                    (c == 0 ? (x - keyplaneRect.x) : gapX * 0.5) + w +
                        (c == colCount - 1 ? std::max(0.0, keyplaneRect.maxX() - (x + w)) : gapX * 0.5),
                    (r == 0 ? (y - keyplaneRect.y) : gapY * 0.5) + rowH +
                        (r == rowCount - 1 ? std::max(0.0, keyplaneRect.maxY() - (y + rowH)) : gapY * 0.5),
                };
                cells.push_back({spec, vis, hit, r, c});
                x += w + gapX;
            }
        }
        return cells;
    }

    // 生成 6 大输入框上下文顶栏项（最右侧统一提供形态/布局/收起 SF Symbol 按钮）
    static std::vector<TopBarItem> buildTopBarItems(InputContextKind context,
                                                    const std::vector<std::string> &quickTypeCandidates,
                                                    PresentationMode mode,
                                                    LandscapeStyle landscapeStyle,
                                                    bool fnRowExpanded,
                                                    const std::string &imeBadgeLabel,
                                                    bool zhUI = true) {
        const bool isFloating = (mode == PresentationMode::Floating);
        std::vector<TopBarItem> items;

        auto appendRightControls = [&]() {
            if (!isFloating) {
                if (mode == PresentationMode::Docked) {
                    items.push_back({
                        "ctrl_style",
                        landscapeStyle == LandscapeStyle::Pro ? "Pro" : (zhUI ? "舒适" : "Comfort"),
                        landscapeStyle == LandscapeStyle::Pro ? "keyboard.badge.ellipsis" : "rectangle.grid.2x2",
                        TopBarActionKind::ToggleLandscapeStyle,
                        0, 0, "", false, false, 46.0
                    });
                }
                items.push_back({
                    "ctrl_mode",
                    "",
                    "macwindow.on.rectangle",
                    TopBarActionKind::TogglePresentation,
                    0, 0, "", false, false, 38.0
                });
                items.push_back({
                    "ctrl_dismiss",
                    "",
                    "keyboard.chevron.compact.down",
                    TopBarActionKind::DismissKeyboard,
                    0, 0, "", false, false, 38.0
                });
            } else {
                items.push_back({
                    "ctrl_mode",
                    "",
                    "rectangle.bottomhalf.inset.filled",
                    TopBarActionKind::TogglePresentation,
                    0, 0, "", false, false, 34.0
                });
                items.push_back({
                    "ctrl_dismiss",
                    "",
                    "keyboard.chevron.compact.down",
                    TopBarActionKind::DismissKeyboard,
                    0, 0, "", false, false, 34.0
                });
            }
        };

        switch (context) {
            case InputContextKind::Password: {
                // 密码框硬熔断：严禁出现任何 QuickType 候选，仅保留安全标识、粘贴与清空
                items.push_back({
                    "pw_badge",
                    zhUI ? "安全输入" : "Secure",
                    "lock.shield.fill",
                    TopBarActionKind::StatusBadge,
                    0, 0, "", false, false, isFloating ? 72.0 : 88.0
                });
                items.push_back({"pw_sp", "", "", TopBarActionKind::Spacer, 0, 0, "", false, true, 6.0});
                items.push_back({
                    "pw_paste",
                    isFloating ? "" : (zhUI ? "粘贴" : "Paste"),
                    "doc.on.clipboard",
                    TopBarActionKind::Combo,
                    HidMod::kCmd, HidKey::kV, "", false, false, isFloating ? 38.0 : 62.0
                });
                items.push_back({
                    "pw_clear",
                    isFloating ? "" : (zhUI ? "清空" : "Clear"),
                    "xmark.circle",
                    TopBarActionKind::ClearField,
                    0, 0, "", false, false, isFloating ? 38.0 : 62.0
                });
                appendRightControls();
                return items;
            }

            case InputContextKind::URL: {
                items.push_back({"url_slash", "/", "", TopBarActionKind::Literal, 0, 0, "/", false, false, 36.0});
                items.push_back({"url_dot", ".", "", TopBarActionKind::Literal, 0, 0, ".", false, false, 36.0});
                items.push_back({"url_colon", ":", "", TopBarActionKind::Literal, 0, 0, ":", false, false, 36.0});
                items.push_back({"url_com", ".com", "", TopBarActionKind::Literal, 0, 0, ".com", false, false, 46.0});
                if (!isFloating) {
                    items.push_back({"url_https", "https://", "", TopBarActionKind::Literal, 0, 0, "https://", true, false, 70.0});
                }
                items.push_back({"url_sp", "", "", TopBarActionKind::Spacer, 0, 0, "", false, true, 4.0});
                appendRightControls();
                return items;
            }

            case InputContextKind::Email: {
                items.push_back({"em_at", "@", "", TopBarActionKind::Literal, 0, 0, "@", true, false, 40.0});
                items.push_back({"em_com", ".com", "", TopBarActionKind::Literal, 0, 0, ".com", false, false, 48.0});
                items.push_back({"em_dot", ".", "", TopBarActionKind::Literal, 0, 0, ".", false, false, 36.0});
                items.push_back({"em_sp", "", "", TopBarActionKind::Spacer, 0, 0, "", false, true, 6.0});
                if (!isFloating) {
                    items.push_back({
                        "em_paste", zhUI ? "粘贴" : "Paste", "doc.on.clipboard",
                        TopBarActionKind::Combo, HidMod::kCmd, HidKey::kV, "", false, false, 60.0
                    });
                }
                appendRightControls();
                return items;
            }

            case InputContextKind::Terminal: {
                if (fnRowExpanded && !isFloating) {
                    items.push_back({
                        "tm_fn_back", "Term", "chevron.left",
                        TopBarActionKind::ToggleFnRow, 0, 0, "", true, false, 56.0
                    });
                    for (int n = 1; n <= 12; ++n) {
                        items.push_back({
                            "tm_f" + std::to_string(n),
                            "F" + std::to_string(n),
                            "",
                            TopBarActionKind::Combo,
                            0,
                            static_cast<uint8_t>(HidKey::kF1 + (n - 1)),
                            "",
                            false,
                            true,
                            34.0
                        });
                    }
                    appendRightControls();
                    return items;
                }
                items.push_back({"tm_esc", "Esc", "", TopBarActionKind::Combo, 0, HidKey::kEscape, "", false, false, 38.0});
                items.push_back({"tm_tab", "Tab", "", TopBarActionKind::Combo, 0, HidKey::kTab, "", false, false, 38.0});
                items.push_back({"tm_cc", "Ctrl+C", "", TopBarActionKind::Combo, HidMod::kCtrl, HidKey::kC, "", false, false, isFloating ? 46.0 : 54.0});
                items.push_back({"tm_cd", "Ctrl+D", "", TopBarActionKind::Combo, HidMod::kCtrl, HidKey::kD, "", false, false, isFloating ? 46.0 : 54.0});
                if (!isFloating) {
                    items.push_back({"tm_pipe", "|", "", TopBarActionKind::Literal, 0, 0, "|", false, false, 34.0});
                    items.push_back({"tm_tilde", "~", "", TopBarActionKind::Literal, 0, 0, "~", false, false, 34.0});
                    items.push_back({"tm_fn", "F1-F12", "", TopBarActionKind::ToggleFnRow, 0, 0, "", fnRowExpanded, false, 58.0});
                }
                items.push_back({"tm_sp", "", "", TopBarActionKind::Spacer, 0, 0, "", false, true, 4.0});
                appendRightControls();
                return items;
            }

            case InputContextKind::CJK: {
                items.push_back({
                    "cjk_badge",
                    imeBadgeLabel.empty() ? (zhUI ? "中文输入法" : "Chinese IME") : imeBadgeLabel,
                    "character.bubble",
                    TopBarActionKind::StatusBadge,
                    0, 0, "", true, false, isFloating ? 76.0 : 104.0
                });
                if (!isFloating) {
                    items.push_back({"cjk_undo", "", "arrow.uturn.backward", TopBarActionKind::Combo, HidMod::kCmd, HidKey::kZ, "", false, false, 36.0});
                    items.push_back({"cjk_copy", "", "doc.on.doc", TopBarActionKind::Combo, HidMod::kCmd, HidKey::kC, "", false, false, 36.0});
                    items.push_back({"cjk_paste", "", "doc.on.clipboard", TopBarActionKind::Combo, HidMod::kCmd, HidKey::kV, "", false, false, 36.0});
                }
                items.push_back({"cjk_sp", "", "", TopBarActionKind::Spacer, 0, 0, "", false, true, 4.0});
                appendRightControls();
                return items;
            }

            case InputContextKind::Normal:
            default: {
                if (!isFloating) {
                    items.push_back({"n_undo", "", "arrow.uturn.backward", TopBarActionKind::Combo, HidMod::kCmd, HidKey::kZ, "", false, false, 36.0});
                    items.push_back({"n_copy", "", "doc.on.doc", TopBarActionKind::Combo, HidMod::kCmd, HidKey::kC, "", false, false, 36.0});
                    items.push_back({"n_paste", "", "doc.on.clipboard", TopBarActionKind::Combo, HidMod::kCmd, HidKey::kV, "", false, false, 36.0});
                }
                if (!quickTypeCandidates.empty()) {
                    const size_t limit = std::min<size_t>(3, quickTypeCandidates.size());
                    for (size_t i = 0; i < limit; ++i) {
                        items.push_back({
                            "qt_" + std::to_string(i),
                            quickTypeCandidates[i],
                            "",
                            TopBarActionKind::QuickTypeCandidate,
                            0, 0, quickTypeCandidates[i],
                            i == 0,
                            true,
                            46.0
                        });
                    }
                } else {
                    items.push_back({"n_sp", "", "", TopBarActionKind::Spacer, 0, 0, "", false, true, 8.0});
                }
                appendRightControls();
                return items;
            }
        }
    }

private:
    static KeySpec makeChar(const char *id,
                            uint8_t usage,
                            const char *label,
                            const char *shifted,
                            const char *flickLbl,
                            uint8_t flickUsage,
                            bool flickShift,
                            const char *flickUni = "",
                            double weight = 1.0) {
        KeySpec k;
        k.id = id;
        k.role = KeyRole::Character;
        k.style = KeyStyle::Standard;
        k.weight = weight;
        k.usage = usage;
        k.label = label;
        k.shiftedLabel = shifted ? shifted : label;
        if (flickLbl && *flickLbl) {
            k.flickLabel = flickLbl;
            k.flickUsage = flickUsage;
            k.flickShift = flickShift;
            if (flickUni && *flickUni) k.flickUnicode = flickUni;
        }
        k.variants = variantsForKey(label, false);
        return k;
    }

    static KeySpec makeSym(const char *id,
                           uint8_t usage,
                           bool primaryShift,
                           const char *label,
                           double weight = 1.0) {
        KeySpec k;
        k.id = id;
        k.role = KeyRole::Character;
        k.style = KeyStyle::Standard;
        k.weight = weight;
        k.usage = usage;
        k.primaryShift = primaryShift;
        k.label = label;
        k.shiftedLabel = label;
        k.variants = variantsForKey(label, false);
        return k;
    }

    static KeySpec makeFunc(const char *id,
                            KeyRole role,
                            double weight,
                            const char *label,
                            const char *sfSymbol,
                            uint8_t usage = 0,
                            uint8_t modBit = 0,
                            KeyLayer targetLayer = KeyLayer::Letters) {
        KeySpec k;
        k.id = id;
        k.role = role;
        k.style = KeyStyle::Function;
        k.weight = weight;
        k.usage = usage;
        k.modBit = modBit;
        k.targetLayer = targetLayer;
        if (label) k.label = label;
        if (sfSymbol) k.sfSymbol = sfSymbol;
        return k;
    }

    static KeySpec makeReturn(InputContextKind ctx, bool isFloating, double weight) {
        const auto meta = returnMeta(ctx);
        KeySpec k;
        k.id = "ret";
        k.role = KeyRole::Enter;
        k.style = meta.accentStyle ? KeyStyle::Accent : KeyStyle::Function;
        k.weight = weight;
        k.usage = HidKey::kEnter;
        k.label = isFloating ? "" : meta.zhTitle;
        k.sfSymbol = meta.sfSymbol;
        return k;
    }

    static std::vector<KeySpec> buildBottomRow(KeyLayer layer,
                                               bool isFloating,
                                               bool isPortrait,
                                               bool isPro,
                                               InputContextKind context) {
        const KeyLayer nextLayer = (layer == KeyLayer::Letters) ? KeyLayer::Numbers : KeyLayer::Letters;
        const char *layerLbl = (layer == KeyLayer::Letters) ? "123" : "ABC";

        if (isFloating) {
            return {
                makeFunc("layer_l", KeyRole::LayerSwitch, 1.15, layerLbl, "", 0, 0, nextLayer),
                makeFunc("space", KeyRole::Space, 2.55, "", "", HidKey::kSpace),
                makeReturn(context, true, 1.30),
            };
        }

        if (isPortrait) {
            // 竖屏底部全宽：剥离 Tab/Caps/方向键，提供约 45% 宽大空格键（4.5 / 10.0 = 45%）
            return {
                makeFunc("globe", KeyRole::Globe, 1.15, "", "globe"),
                makeFunc("layer_l", KeyRole::LayerSwitch, 1.35, layerLbl, "", 0, 0, nextLayer),
                makeFunc("space", KeyRole::Space, 4.50, "", "", HidKey::kSpace),
                makeFunc("layer_r", KeyRole::LayerSwitch, 1.50, layerLbl, "", 0, 0, nextLayer),
                makeFunc("dismiss", KeyRole::Dismiss, 1.50, "", "keyboard.chevron.compact.down"),
            };
        }

        if (isPro) {
            // 横屏 Pro：完整 Ctrl / Option / Cmd + 空格 + 右下独立四向方向键簇 + 收起
            return {
                makeFunc("layer_l", KeyRole::LayerSwitch, 1.25, layerLbl, "", 0, 0, nextLayer),
                makeFunc("globe", KeyRole::Globe, 0.95, "", "globe"),
                makeFunc("ctrl_l", KeyRole::Modifier, 0.95, "ctrl", "control", 0, HidMod::kCtrl),
                makeFunc("opt_l", KeyRole::Modifier, 0.95, "opt", "option", 0, HidMod::kOpt),
                makeFunc("cmd_l", KeyRole::Modifier, 1.05, "cmd", "command", 0, HidMod::kCmd),
                makeFunc("space", KeyRole::Space, 4.65, "", "", HidKey::kSpace),
                makeFunc("arr_l", KeyRole::Arrow, 0.85, "", "arrow.left", HidKey::kLeftArrow),
                makeFunc("arr_u", KeyRole::Arrow, 0.85, "", "arrow.up", HidKey::kUpArrow),
                makeFunc("arr_d", KeyRole::Arrow, 0.85, "", "arrow.down", HidKey::kDownArrow),
                makeFunc("arr_r", KeyRole::Arrow, 0.85, "", "arrow.right", HidKey::kRightArrow),
                makeFunc("dismiss", KeyRole::Dismiss, 1.10, "", "keyboard.chevron.compact.down"),
            };
        }

        // 横屏 Comfort：大键帽精简横屏（保留 Cmd + 宽大空格 + 无右下 4 方向键）
        return {
            makeFunc("layer_l", KeyRole::LayerSwitch, 1.30, layerLbl, "", 0, 0, nextLayer),
            makeFunc("globe", KeyRole::Globe, 1.05, "", "globe"),
            makeFunc("cmd_l", KeyRole::Modifier, 1.05, "cmd", "command", 0, HidMod::kCmd),
            makeFunc("space", KeyRole::Space, 6.20, "", "", HidKey::kSpace),
            makeFunc("layer_r", KeyRole::LayerSwitch, 1.25, layerLbl, "", 0, 0, nextLayer),
            makeFunc("dismiss", KeyRole::Dismiss, 1.15, "", "keyboard.chevron.compact.down"),
        };
    }

    static std::vector<std::vector<KeySpec>> buildLetterRows(bool isFloating,
                                                             bool isPortrait,
                                                             bool isPro,
                                                             bool isChinese,
                                                             InputContextKind context) {
        std::vector<KeySpec> r1;
        if (isPro) {
            r1.push_back(makeFunc("tab", KeyRole::Tab, 1.35, "tab", "arrow.right.to.line", HidKey::kTab));
        }
        r1.push_back(makeChar("q", HidKey::kQ, "q", "Q", "1", HidKey::kNum1, false));
        r1.push_back(makeChar("w", HidKey::kW, "w", "W", "2", HidKey::kNum2, false));
        r1.push_back(makeChar("e", HidKey::kE, "e", "E", "3", HidKey::kNum3, false));
        r1.push_back(makeChar("r", HidKey::kR, "r", "R", "4", HidKey::kNum4, false));
        r1.push_back(makeChar("t", HidKey::kT, "t", "T", "5", HidKey::kNum5, false));
        r1.push_back(makeChar("y", HidKey::kY, "y", "Y", "6", HidKey::kNum6, false));
        r1.push_back(makeChar("u", HidKey::kU, "u", "U", "7", HidKey::kNum7, false));
        r1.push_back(makeChar("i", HidKey::kI, "i", "I", "8", HidKey::kNum8, false));
        r1.push_back(makeChar("o", HidKey::kO, "o", "O", "9", HidKey::kNum9, false));
        r1.push_back(makeChar("p", HidKey::kP, "p", "P", "0", HidKey::kNum0, false));
        if (!isFloating) {
            r1.push_back(makeFunc("bs", KeyRole::Backspace, isPro ? 1.50 : 1.35, "", "delete.left", HidKey::kBackspace));
        }

        std::vector<KeySpec> r2;
        if (isPro) {
            r2.push_back(makeFunc("caps", KeyRole::CapsLock, 1.60, "caps", "capslock", HidKey::kCapsLock));
        }
        r2.push_back(makeChar("a", HidKey::kA, "a", "A", "@", HidKey::kNum2, true));
        r2.push_back(makeChar("s", HidKey::kS, "s", "S", "#", HidKey::kNum3, true));
        r2.push_back(makeChar("d", HidKey::kD, "d", "D", isChinese ? "¥" : "$",
                              isChinese ? 0 : HidKey::kNum4, !isChinese, isChinese ? "¥" : ""));
        r2.push_back(makeChar("f", HidKey::kF, "f", "F", "&", HidKey::kNum7, true));
        r2.push_back(makeChar("g", HidKey::kG, "g", "G", "*", HidKey::kNum8, true));
        r2.push_back(makeChar("h", HidKey::kH, "h", "H", "(", HidKey::kNum9, true));
        r2.push_back(makeChar("j", HidKey::kJ, "j", "J", ")", HidKey::kNum0, true));
        r2.push_back(makeChar("k", HidKey::kK, "k", "K", "'", HidKey::kQuote, false));
        r2.push_back(makeChar("l", HidKey::kL, "l", "L", "\"", HidKey::kQuote, true));
        if (!isFloating) {
            r2.push_back(makeReturn(context, false, isPro ? 1.75 : 1.95));
        }

        std::vector<KeySpec> r3;
        r3.push_back(makeFunc("lshift", KeyRole::Modifier, isPro ? 1.50 : (isFloating ? 1.30 : 1.15),
                              "", "shift", 0, HidMod::kShift));
        r3.push_back(makeChar("z", HidKey::kZ, "z", "Z", "%", HidKey::kNum5, true));
        r3.push_back(makeChar("x", HidKey::kX, "x", "X", "-", HidKey::kMinus, false));
        r3.push_back(makeChar("c", HidKey::kC, "c", "C", "+", HidKey::kEqual, true));
        r3.push_back(makeChar("v", HidKey::kV, "v", "V", "=", HidKey::kEqual, false));
        r3.push_back(makeChar("b", HidKey::kB, "b", "B", "/", HidKey::kSlash, false));
        r3.push_back(makeChar("n", HidKey::kN, "n", "N", ";", HidKey::kSemicolon, false));
        r3.push_back(makeChar("m", HidKey::kM, "m", "M", ":", HidKey::kSemicolon, true));
        if (!isFloating) {
            r3.push_back(makeChar("comma", HidKey::kComma, isChinese ? "，" : ",", "<",
                                  isChinese ? "！" : "!", HidKey::kNum1, true));
            r3.push_back(makeChar("dot", HidKey::kPeriod, isChinese ? "。" : ".", ">",
                                  isChinese ? "？" : "?", HidKey::kSlash, true));
            r3.push_back(makeFunc("rshift", KeyRole::Modifier, isPro ? 1.50 : 1.25,
                                  "", "shift", 0, HidMod::kShift));
        } else {
            r3.push_back(makeFunc("bs", KeyRole::Backspace, 1.30, "", "delete.left", HidKey::kBackspace));
        }

        auto r4 = buildBottomRow(KeyLayer::Letters, isFloating, isPortrait, isPro, context);
        r4[isFloating ? 1 : (isPortrait ? 2 : (isPro ? 5 : 3))].style = KeyStyle::Spacebar;
        return {r1, r2, r3, r4};
    }

    static std::vector<std::vector<KeySpec>> buildFloatingSymbolRows(KeyLayer layer,
                                                                     bool isChinese,
                                                                     InputContextKind context) {
        const bool isNum = (layer == KeyLayer::Numbers);
        std::vector<KeySpec> r1, r2, r3;
        if (isNum) {
            for (int i = 0; i < 10; ++i) {
                const char ch[2] = {static_cast<char>(i == 9 ? '0' : ('1' + i)), '\0'};
                r1.push_back(makeSym(ch, static_cast<uint8_t>(HidKey::kNum1 + i), false, ch));
            }
            r2 = {
                makeSym("minus", HidKey::kMinus, false, "-"),
                makeSym("slash", HidKey::kSlash, false, "/"),
                makeSym("colon", HidKey::kSemicolon, true, isChinese ? "：" : ":"),
                makeSym("semi", HidKey::kSemicolon, false, isChinese ? "；" : ";"),
                makeSym("lparen", HidKey::kNum9, true, "("),
                makeSym("rparen", HidKey::kNum0, true, ")"),
                makeSym("dollar", HidKey::kNum4, true, isChinese ? "¥" : "$"),
                makeSym("amp", HidKey::kNum7, true, "&"),
                makeSym("at", HidKey::kNum2, true, "@"),
                makeSym("dquote", HidKey::kQuote, true, "\""),
            };
        } else {
            r1 = {
                makeSym("lb", HidKey::kLBracket, false, "["),
                makeSym("rb", HidKey::kRBracket, false, "]"),
                makeSym("lc", HidKey::kLBracket, true, "{"),
                makeSym("rc", HidKey::kRBracket, true, "}"),
                makeSym("hash", HidKey::kNum3, true, "#"),
                makeSym("pct", HidKey::kNum5, true, "%"),
                makeSym("caret", HidKey::kNum6, true, "^"),
                makeSym("star", HidKey::kNum8, true, "*"),
                makeSym("plus", HidKey::kEqual, true, "+"),
                makeSym("eq", HidKey::kEqual, false, "="),
            };
            r2 = {
                makeSym("under", HidKey::kMinus, true, "_"),
                makeSym("bsl", HidKey::kBackslash, false, "\\"),
                makeSym("pipe", HidKey::kBackslash, true, "|"),
                makeSym("tilde", HidKey::kGrave, true, "~"),
                makeSym("lt", HidKey::kComma, true, "<"),
                makeSym("gt", HidKey::kPeriod, true, ">"),
                makeSym("grave", HidKey::kGrave, false, "`"),
                makeSym("quote", HidKey::kQuote, false, "'"),
                makeSym("quest", HidKey::kSlash, true, "?"),
                makeSym("bang", HidKey::kNum1, true, "!"),
            };
        }
        r3 = {
            makeFunc("sym_sw", KeyRole::LayerSwitch, 1.35, isNum ? "#+=" : "123", "",
                     0, 0, isNum ? KeyLayer::Symbols : KeyLayer::Numbers),
            makeSym("dot", HidKey::kPeriod, false, isChinese ? "。" : "."),
            makeSym("comma", HidKey::kComma, false, isChinese ? "，" : ","),
            makeSym("quest2", HidKey::kSlash, true, isChinese ? "？" : "?"),
            makeSym("bang2", HidKey::kNum1, true, isChinese ? "！" : "!"),
            makeSym("quote2", HidKey::kQuote, false, "'"),
            makeFunc("bs", KeyRole::Backspace, 1.35, "", "delete.left", HidKey::kBackspace),
        };
        auto r4 = buildBottomRow(layer, true, false, false, context);
        r4[1].style = KeyStyle::Spacebar;
        return {r1, r2, r3, r4};
    }

    static std::vector<std::vector<KeySpec>> buildNumberRows(bool isFloating,
                                                             bool isPortrait,
                                                             bool isPro,
                                                             bool isChinese,
                                                             InputContextKind context) {
        std::vector<KeySpec> r1;
        if (isPro) r1.push_back(makeFunc("tab", KeyRole::Tab, 1.35, "tab", "arrow.right.to.line", HidKey::kTab));
        for (int i = 0; i < 10; ++i) {
            const char ch[2] = {static_cast<char>(i == 9 ? '0' : ('1' + i)), '\0'};
            r1.push_back(makeSym(ch, static_cast<uint8_t>(HidKey::kNum1 + i), false, ch));
        }
        r1.push_back(makeFunc("bs", KeyRole::Backspace, isPro ? 1.50 : 1.35, "", "delete.left", HidKey::kBackspace));

        std::vector<KeySpec> r2;
        if (isPro) r2.push_back(makeFunc("sym_sw1", KeyRole::LayerSwitch, 1.60, "#+=", "", 0, 0, KeyLayer::Symbols));
        r2.push_back(makeSym("at", HidKey::kNum2, true, "@"));
        r2.push_back(makeSym("hash", HidKey::kNum3, true, "#"));
        r2.push_back(makeSym("dollar", HidKey::kNum4, true, isChinese ? "¥" : "$"));
        r2.push_back(makeSym("amp", HidKey::kNum7, true, "&"));
        r2.push_back(makeSym("star", HidKey::kNum8, true, "*"));
        r2.push_back(makeSym("lparen", HidKey::kNum9, true, "("));
        r2.push_back(makeSym("rparen", HidKey::kNum0, true, ")"));
        r2.push_back(makeSym("quote", HidKey::kQuote, false, "'"));
        r2.push_back(makeSym("dquote", HidKey::kQuote, true, "\""));
        r2.push_back(makeReturn(context, false, isPro ? 1.75 : 1.95));

        std::vector<KeySpec> r3 = {
            makeFunc("sym_sw2", KeyRole::LayerSwitch, isPro ? 1.50 : 1.15, "#+=", "", 0, 0, KeyLayer::Symbols),
            makeSym("pct", HidKey::kNum5, true, "%"),
            makeSym("minus", HidKey::kMinus, false, "-"),
            makeSym("plus", HidKey::kEqual, true, "+"),
            makeSym("eq", HidKey::kEqual, false, "="),
            makeSym("slash", HidKey::kSlash, false, "/"),
            makeSym("semi", HidKey::kSemicolon, false, ";"),
            makeSym("colon", HidKey::kSemicolon, true, ":"),
            makeSym("comma", HidKey::kComma, false, isChinese ? "，" : ","),
            makeSym("dot", HidKey::kPeriod, false, isChinese ? "。" : "."),
            makeFunc("sym_sw3", KeyRole::LayerSwitch, isPro ? 1.50 : 1.25, "#+=", "", 0, 0, KeyLayer::Symbols),
        };
        auto r4 = buildBottomRow(KeyLayer::Numbers, isFloating, isPortrait, isPro, context);
        r4[isPortrait ? 2 : (isPro ? 5 : 3)].style = KeyStyle::Spacebar;
        return {r1, r2, r3, r4};
    }

    static std::vector<std::vector<KeySpec>> buildSymbolRows(bool isFloating,
                                                             bool isPortrait,
                                                             bool isPro,
                                                             bool isChinese,
                                                             InputContextKind context) {
        std::vector<KeySpec> r1;
        if (isPro) r1.push_back(makeFunc("tab", KeyRole::Tab, 1.35, "tab", "arrow.right.to.line", HidKey::kTab));
        r1.push_back(makeSym("lb", HidKey::kLBracket, false, "["));
        r1.push_back(makeSym("rb", HidKey::kRBracket, false, "]"));
        r1.push_back(makeSym("lc", HidKey::kLBracket, true, "{"));
        r1.push_back(makeSym("rc", HidKey::kRBracket, true, "}"));
        r1.push_back(makeSym("hash2", HidKey::kNum3, true, "#"));
        r1.push_back(makeSym("pct2", HidKey::kNum5, true, "%"));
        r1.push_back(makeSym("caret", HidKey::kNum6, true, "^"));
        r1.push_back(makeSym("star2", HidKey::kNum8, true, "*"));
        r1.push_back(makeSym("plus2", HidKey::kEqual, true, "+"));
        r1.push_back(makeSym("eq2", HidKey::kEqual, false, "="));
        r1.push_back(makeFunc("bs", KeyRole::Backspace, isPro ? 1.50 : 1.35, "", "delete.left", HidKey::kBackspace));

        std::vector<KeySpec> r2;
        if (isPro) r2.push_back(makeFunc("num_sw1", KeyRole::LayerSwitch, 1.60, "123", "", 0, 0, KeyLayer::Numbers));
        r2.push_back(makeSym("under", HidKey::kMinus, true, "_"));
        r2.push_back(makeSym("bsl", HidKey::kBackslash, false, "\\"));
        r2.push_back(makeSym("pipe", HidKey::kBackslash, true, "|"));
        r2.push_back(makeSym("tilde", HidKey::kGrave, true, "~"));
        r2.push_back(makeSym("lt", HidKey::kComma, true, "<"));
        r2.push_back(makeSym("gt", HidKey::kPeriod, true, ">"));
        r2.push_back(makeSym("grave", HidKey::kGrave, false, "`"));
        r2.push_back(makeSym("dot2", HidKey::kPeriod, false, isChinese ? "。" : "."));
        r2.push_back(makeSym("comma2", HidKey::kComma, false, isChinese ? "，" : ","));
        r2.push_back(makeReturn(context, false, isPro ? 1.75 : 1.95));

        std::vector<KeySpec> r3 = {
            makeFunc("num_sw2", KeyRole::LayerSwitch, isPro ? 1.50 : 1.15, "123", "", 0, 0, KeyLayer::Numbers),
            makeSym("s_bang", HidKey::kNum1, true, isChinese ? "！" : "!"),
            makeSym("s_qst", HidKey::kSlash, true, isChinese ? "？" : "?"),
            makeSym("s_at", HidKey::kNum2, true, "@"),
            makeSym("s_dlr", HidKey::kNum4, true, isChinese ? "¥" : "$"),
            makeSym("s_amp", HidKey::kNum7, true, "&"),
            makeSym("s_qt", HidKey::kQuote, false, "'"),
            makeSym("s_dqt", HidKey::kQuote, true, "\""),
            makeSym("s_sl", HidKey::kSlash, false, "/"),
            makeSym("s_col", HidKey::kSemicolon, true, ":"),
            makeFunc("num_sw3", KeyRole::LayerSwitch, isPro ? 1.50 : 1.25, "123", "", 0, 0, KeyLayer::Numbers),
        };
        auto r4 = buildBottomRow(KeyLayer::Symbols, isFloating, isPortrait, isPro, context);
        r4[isPortrait ? 2 : (isPro ? 5 : 3)].style = KeyStyle::Spacebar;
        return {r1, r2, r3, r4};
    }
};

}  // namespace pad::osk
