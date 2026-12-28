// SPDX-License-Identifier: BSD-2-Clause-Patent
// 用真实的消息入口和输出序列化器检查实时编码，不依赖设备。
static int testRealtime() {
    std::vector<uint8_t> reply;
    unsigned sends = 0;
    struct Receiver { std::vector<uint8_t> *reply; unsigned *sends; Session *session; } receiver{&reply, &sends, nullptr};
    auto *client = static_cast<Client *>(vt_host_client_open(&receiver, [](void *ctx, const uint8_t *m, uint32_t n) {
        auto &r = *static_cast<Receiver *>(ctx);
        r.reply->assign(m, m + n);
        ++*r.sends;
        r.session->replied = true;
        return true;
    }, nullptr, 1));
    Session &s = *(client->sessions = receiver.session = new Session());
    s.client = client;
    s.lock = IOLockAlloc();
    s.surfaceLock = IOLockAlloc();
    memcpy(s.uuid, uuid, 16);
    s.encoder = true;
    s.codec = cc("hvc1");
    s.width = 128; s.height = 96;
    uint8_t raw[4096];
    Writer setup(raw, sizeof raw);
    setup.header(cc("emul"), FlagRequest, uuid, 1);
    Plist p;
    int countKey = p.string("NumberOfFrames"), count = p.integer(4);
    int names[] = {p.string("EnableLowLatencyRateControl"), p.string("DPBRequirements"),
                   p.string("ColorPrimaries"), p.string("ExpectedFrameRate"), p.string("ProfileLevel")};
    int vals[] = {p.boolean(true), p.dict(&countKey, &count, 1), p.string("ITU_R_709_2"),
                  p.integer(30), p.string("HEVC_Main_AutoLevel")};
    setup.plist(cc(",pro"), p, p.dict(names, vals, 5));
    assert(setup.ok() && vt_host_message(client, raw, setup.size(), nullptr, 0) == 0);
    assert(s.encLowLatency && s.encDpb && s.encDpbLimit == 4 && s.encColorPrim == 1 && s.encProfile == 0);
    std::vector<uint8_t> bad;
    para(bad, cc(",vdi"), cc("=vdi"), be((127ull << 32) | 96, 8));
    assert(startEncoder(&s, bad.data(), bad.size()) == -12902);
    s.workerRunning = s.outputStreaming = true;
    const uint32_t sid = 77;
    s.knownCount = 1;
    s.known[0].id = sid;
    auto &view = s.known[0].view;
    view = {0x4000, 128 * 144, sid, cc("420f"), 2, {{128, 96, 0, 128}, {64, 48, 128 * 96, 128}}};
    Writer frame(raw, sizeof raw);
    frame.header(cc("efrm"), FlagRequest, uuid, 2);
    frame.s64(cc(",frm"), 621);
    frame.uuid(cc(",uui"), uuid);
    int num = p.string("FrameNumber"), val = p.integer(10);
    int refKeys[] = {num, p.string("ReferenceType")}, refVals[] = {val, p.integer(1)};
    int ref = p.dict(refKeys, refVals, 2);
    int entries = p.string("DPBReferenceFrames"), list = p.array(&ref, 1);
    int fk[] = {p.string("SetDPB"), p.string("AttachDPB"), p.string("EncoderForceKeyframe")};
    int fv[] = {p.dict(&entries, &list, 1), p.boolean(true), p.boolean(true)};
    frame.plist(cc(",fpr"), p, p.dict(fk, fv, 3));
    assert(frame.ok());
    std::vector<uint8_t> msg(raw, raw + frame.size());
    auto field = [&](uint32_t key) {
        int32_t value;
        assert(paramS32(reply.data(), reply.size(), key, value));
        return value;
    };
    auto submit = [&](bool ok) {
        const auto before = sends;
        assert(vt_host_message(client, msg.data(), msg.size(), &sid, 1) == 0);
        assert(sends == before + 1 && be32(reply.data() + 8) == cc("efrm"));
        assert(field(cc(",err")) == (ok ? 0 : -12902) && field(cc(",inf")) == int(ok));
    };
    submit(false);
    std::vector<uint8_t> pts(24);
    put32(pts.data() + 8, 600); put32(pts.data() + 12, 1);
    para(msg, cc(",pts"), cc("=tim"), pts);
    --view.size; submit(false); ++view.size;
    view.format = cc("xxxx"); submit(false); view.format = cc("420f");
    assert(!s.frameHead);
    submit(true);
    auto &f = s.frames[0];
    assert(f.forceKey && f.dpb.supplied && f.dpb.count == 1 && f.dpbLimit == 4);
    f.dpb.advance(false, false, f.dpbLimit, s.encLastNumber, s.encDistance, f.pts);
    assert(f.dpb.count == 2 && f.dpb.entries[1].number == 11);
    const uint8_t nal[] = {0, 0, 0, 2, 0x26, 1};
    Param sbf, id;
    auto checkDrop = [&] {
        assert(be32(reply.data() + 8) == cc("Eemt") && field(cc(",err")) && field(cc(",efl")) == 3);
        int64_t number;
        assert(paramS64(reply.data(), reply.size(), cc(",frm"), number) && number == 621);
        assert(param(reply.data(), reply.size(), cc(",uui"), id) && id.size == 16 && !memcmp(id.value, uuid, 16));
        assert(!param(reply.data(), reply.size(), cc(",sbf"), sbf));
    };
    emitEncoded(&s, f, nal, sizeof nal, true, 0);
    checkDrop();
    s.vpsSize = s.ppsSize = s.spsSize = 220;
    memset(s.sps, 1, sizeof s.sps);
    emitEncoded(&s, f, nal, sizeof nal, false, 0);
    assert(!field(cc(",err")) && field(cc(",efl")) == 1 && param(reply.data(), reply.size(), cc(",sbf"), sbf));
    Atom top, sary, array, dict;
    assert(find(sbf.value, sbf.size, cc("sbuf"), top) && find(top.body, top.size, cc("sary"), sary));
    assert(find(sary.body, sary.size, cc("aray"), array) && find(array.body, array.size, cc("dict"), dict));
    assert(std::string((const char *)dict.body, dict.size).find("DecodedPictureBuffer") != std::string::npos);
    assert(std::string((const char *)top.body, top.size).find("FullRangeVideo") != std::string::npos);
    uint8_t filler[RtFillerBytes];
    appendRtFiller(filler, true);
    assert(be32(filler) == 1024 && filler[4] == 0x4c && filler[5] == 1 && filler[RtFillerBytes - 1] == 0x80);
    dropEncoded(&s, &f, -12911);
    checkDrop();
    assert(s.frameHead == s.frameTail);
    s.workerRunning = s.outputStreaming = false;
    vt_host_client_close(client);
    puts("ok");
    return 0;
}
