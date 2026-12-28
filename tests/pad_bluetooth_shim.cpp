// SPDX-License-Identifier: BSD-2-Clause-Patent
// Scan address selection across fragmented H4 completions, partial reads and resets.
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <algorithm>
#include <vector>
#define IOLog(...) do { if (false) printf(__VA_ARGS__); } while (0)
#include "../package/PadBluetoothHciShim.inc"

static std::vector<uint8_t> out, in;
static size_t accept = SIZE_MAX;
static size_t deliver(const uint8_t *p, size_t n) { n = n < accept ? n : accept; out.insert(out.end(), p, p + n); return n; }
static uint32_t take(uint8_t *p, uint32_t n) {
    n = n < in.size() ? n : uint32_t(in.size());
    memcpy(p, in.data(), n); in.erase(in.begin(), in.begin() + n);
    return n;
}
static void receive(PadBtVscShim &s, std::vector<uint8_t> e, size_t piece) {
    out.clear();
    for (size_t at = 0; at < e.size();) at += s.forwardRealRx(&e[at], std::min(piece, e.size() - at), deliver);
    assert(out == e);                                     // nothing of it is changed on the way
}
// The own address type that the chip sees in 0x2041 and 0x200b when macOS asks for `type`.
static void scan(PadBtVscShim &s, uint8_t type, uint8_t sees) {
    in = {0x01, 0x41, 0x20, 8, type, 0, 1, 0, 0x30, 0, 0x30, 0};
    assert(s.pullFrame(take) == 1 && s.txHave == 12 && s.txBuf[4] == sees); s.consumeForwarded();
    in = {0x01, 0x0b, 0x20, 7, 0, 0x30, 0, 0x30, 0, type, 0};
    assert(s.pullFrame(take) == 1 && s.txHave == 11 && s.txBuf[9] == sees); s.consumeForwarded();
}
static void randomAddress(PadBtVscShim &s, uint8_t status, size_t piece) {
    const bool previous = s.hasRandomAddress;
    in = {0x01, 0x05, 0x20, 6, 1, 2, 3, 4, 5, 0x46};
    assert(s.pullFrame(take) == 1 && s.txHave == 10); s.consumeForwarded();
    assert(s.hasRandomAddress == previous);
    receive(s, {0x04, 0x0e, 4, 1, 0x05, 0x20, status}, piece);
}

int main() {
    for (size_t piece = 1; piece < 9; ++piece)
        for (size_t some : {size_t(1), size_t(3), SIZE_MAX}) {
            static PadBtVscShim s; s = {}; s.reset();
            accept = some;
            scan(s, 3, 2); scan(s, 1, 0); scan(s, 0, 0);
            randomAddress(s, 0x0c, piece); scan(s, 3, 2);                       // refused: a connection request was pending
            receive(s, {0x04, 0x0e, 4, 1, 0x06, 0x20, 0}, piece); scan(s, 3, 2); // the answer to another command
            receive(s, {0x04, 0x0f, 4, 0, 1, 0x05, 0x20}, piece); scan(s, 3, 2); // Command Status
            randomAddress(s, 0, piece); scan(s, 3, 3); scan(s, 1, 1);
            randomAddress(s, 0x0c, piece); scan(s, 3, 3);                       // the first one still holds
            in = {0x01, 0x03, 0x0c, 0};
            assert(s.pullFrame(take) == 1); s.consumeForwarded(); scan(s, 3, 2); // reset
        }
    PadBtVscShim s{};
    s.reset();
    static_assert(sizeof(s.txBuf) == 2048 && sizeof(s.rxBuf) == 2048);
    const uint8_t event[] = {0x04, 0x0e, 4, 1, 0x05, 0x20, 0};
    accept = 6;
    assert(s.forwardRealRx(event, sizeof(event), deliver) == 6 && !s.hasRandomAddress);
    assert(s.forwardRealRx(event + 6, 1, deliver) == 1 && s.hasRandomAddress);
    s.reset();
    receive(s, {0x02, 1, 0, 7, 0, 0x04, 0x0e, 4, 1, 0x05, 0x20, 0}, 3);
    assert(!s.hasRandomAddress); // ACL data, not a command completion
    for (unsigned octets : {0u, 27u, 121u, 251u, 512u}) {
        in = {0x01, 0x22, 0x20, 6, 1, 0, uint8_t(octets), uint8_t(octets >> 8), 0, 1};
        assert(s.pullFrame(take) == 1 && s.txHave == 10);
        assert(unsigned(s.txBuf[6] | s.txBuf[7] << 8) == std::clamp(octets, 27u, 251u));
        s.consumeForwarded();
    }
    puts("pad_bluetooth_shim: OK");
}
