"""Host-only fixtures for the OPD2404 suspend and charging paths."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

HOST = r"""
#include <assert.h>
#include <string.h>
#include "PadRpmhSleepTcs.h"
#include "PadSmemSleepStats.h"
#include "PadUfsSleepPark.h"
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include "PadChargePolicy.h"

static void put(uint8_t *p, uint32_t n) {
    for (unsigned i=0;i<4;i++) p[i]=(uint8_t)(n>>(8*i));
}
static void db_entry(uint8_t *e, const char *id, unsigned a, unsigned n) {
    memcpy(e,id,strlen(id)); put(e+16,a);
    if ((a>>16)==5) { e[20]=8; e[22]=(uint8_t)(n*8); }
}
static void rpmh(void) {
    uint8_t db[512]={0};
    PadSleepCatalog c;
    PadSleepPlan p;
    put(db+4,0x0c0330db); db[8]=3; db[14]=5;
    db[24]=5; db[26]=120; db[28]=216; db[30]=4;
    const char *arc[]={"xo.lvl","cx.lvl","mx.lvl","mmcx.lvl","ebi.lvl"};
    for (unsigned i=0;i<5;i++) db_entry(db+144+24*i,arc[i],0x30000+4*i,0);
    db_entry(db+264,"CN0",0x50000,0);
    db_entry(db+288,"SH1",0x50004,1);
    db_entry(db+312,"QP0",0x50008,2);
    db_entry(db+336,"REMOTE",0x5000c,3);
    db[366]=3; db[374]=2; db[382]=2;
    assert(!padSleepCatalog(db,143,&c) && !padSleepCatalog(db,381,&c));
    assert(padSleepCatalog(db,sizeof db,&c));
    assert(c.count==3 && !c.bcm[0].keep && c.bcm[1].keep && c.bcm[2].keep);
    c.bcm[1].wake=123;
    c.arc[PadCx].wake=7;
    assert(padSleepPlan(&c,false,&p));
    assert(p.sleep[0].used==7 && p.wake[0].used==6);
    assert(!p.sleep[0].cmd[0].data && p.sleep[0].cmd[1].data==(1u<<30));
    assert(p.wake[0].cmd[0].addr==0x50008 && p.wake[0].cmd[0].data==0x6000007b);
    assert(p.wake[0].cmd[2].data==3 && p.wake[0].cmd[3].data==7);
    assert(p.sleep[0].cmd[6].addr==0x30010);
    assert(padSleepPlan(&c,true,&p) && p.sleep[0].cmd[6].addr==0x3000c);
    db[4]=0; assert(!padSleepCatalog(db,sizeof db,&c)); db[4]=0xdb;
    db[284]=9; assert(!padSleepCatalog(db,sizeof db,&c));
    memset(&c,0,sizeof c);
    c.count=17;
    for (unsigned i=0;i<17;i++) {
        c.bcm[i].addr=0x50000+4*i; c.bcm[i].keep=true; c.bcm[i].vcd=(i>=15);
    }
    assert(padSleepPlan(&c,true,&p));
    assert(p.sleep[0].used==15 && p.sleep[1].used==2 && p.wake[1].used==2);
    assert(p.sleep[1].cmd[0].addr==0x5003c && !p.sleep[1].cmd[0].data);
    assert(p.sleep[0].cmd[14].data==(1u<<30) && p.sleep[1].cmd[1].data==(1u<<30));
    c.bcm[16].vcd=0; assert(!padSleepPlan(&c,true,&p));
    c.bcm[15].vcd=0; assert(!padSleepPlan(&c,true,&p));
    c.count=33; assert(!padSleepPlan(&c,true,&p));
}
static void smem(void) {
    uint8_t raw[33]={0}, *p=raw+1;
    PadSmemStats s;
    put(p,0x4450); put(p+4,99); put(p+8,100); put(p+16,50); put(p+24,500);
    assert(!padSmemDecode(p,31,199,&s) && !padSmemDecode(p,32,99,&s));
    assert(padSmemDecode(p,32,199,&s) && s.count==99 && s.ticks==599);
    put(p+16,120); assert(padSmemDecode(p,32,199,&s) && s.ticks==500);
    put(p+16,0); memset(p+24,255,8); assert(!padSmemDecode(p,32,199,&s));
}
typedef struct { unsigned mask,n,seq[24]; } Trace;
static bool step(void *p,enum PadParkStep op) {
    Trace *t=(Trace *)p;
    assert(t->n<24); t->seq[t->n++]=op;
    if (!(t->mask & (1u<<op))) return true;
    t->mask &= ~(1u<<op);
    return false;
}
static void park(void) {
    assert(padParkRoute(true,true,7,7,7)==PadRouteCoherent);
    assert(padParkRoute(true,true,7,0,7)==PadRouteMaintain);
    assert(padParkRoute(true,true,7,7,0x107)==PadRouteMaintain);
    assert(padParkRoute(true,true,7,7,8)==PadRouteUnsafe);
    assert(padParkRoute(true,true,7,7,0x10007)==PadRouteUnsafe);
    assert(padParkRoute(false,true,7,7,7)==PadRouteUnsafe);
    assert(padParkRoute(true,false,7,7,7)==PadRouteUnsafe);
    for (unsigned i=0;i<=PadQuarantine;i++) {
        Trace t; PadParkState s;
        memset(&s,0,sizeof s); memset(&t,0,sizeof t);
        t.mask=1u<<i;
        if (i==PadRestart) t.mask|=1u<<PadNop;
        bool ok=padUfsPark(&s,step,&t);
        assert(ok==(i>PadGate));
        if (!ok) { assert(!s.held && !s.failed); continue; }
        assert(s.gated && s.held && s.asleep && !padUfsPark(&s,step,&t));
        ok=padUfsUnpark(&s,step,&t);
        if (i==PadExit || i==PadNop || i==PadQuarantine) {
            assert(ok && !s.held && !s.failed && !s.asleep && t.seq[t.n-1]==PadThaw);
            if (i==PadQuarantine) {
                assert(t.n==11);
                for (unsigned j=0;j<10;j++) assert(t.seq[j]==j);
            } else assert(t.seq[t.n-3]==PadRestart && t.seq[t.n-2]==PadNop);
            assert(padUfsUnpark(&s,step,&t));
        } else {
            assert(!ok && s.held && s.failed && t.seq[t.n-1]==PadQuarantine);
            assert(!padUfsUnpark(&s,step,&t));
        }
    }
}
static void ports(void) {
    for (unsigned a=0;a<256;a++) for (unsigned b=0;b<256;b++) {
        PadWcdRoute r=routeDpdm((uint8_t)a,(uint8_t)b,true);
        assert(r.enable==(a|0x18) && r.select==((b & ~0x3cu)|0x28));
        r=routeDpdm(r.enable,r.select,false);
        assert((r.enable & 0x60)==(a & 0x60) && r.select==((b & ~0x3cu)|0x14));
    }
    for (unsigned m=0;m<16;m++) assert(padWallSink(m<<19)==(m==1));
    for (unsigned m=0;m<16;m++)
        assert(padWallPort(2,0,m&1,m&2,m&4,m&8)==(m==1));
    assert(!padWallPort(1,0,true,false,false,false));
    assert(!padWallPort(2,1,true,false,false,false));
}
static bool send(PadSvoocState *s, PadSvoocInputs *p, uint8_t cmd) {
    return padVoocStep(s,p,(uint8_t)(0x80|(cmd<<1)),2);
}
static void charge(void) {
    assert(kCode67W==61 && kScVbatOvp==0x2e && kScIbusOcp==0x2a && kScWatchdog==0x13);
    for (int temp=-300;temp<=800;temp++) {
        assert(opd2404_charge_float_mv(temp)<=(temp>=450?4130u:4455u));
        assert(opd2404_charge_request_code(temp)<=61);
    }
    assert(opd2404_charge_float_mv(449)==4455 && opd2404_charge_float_mv(450)==4130);
    PadChargeLimitState st;
    memset(&st,0,sizeof st);
    assert(!opd2404_charge_policy_evaluate(&st,80,80,250,9,9000,true).allow_charging);
    assert(!opd2404_charge_limit_eval(&st,79,80) && opd2404_charge_limit_eval(&st,76,80));
    assert(padScAdc12(0xab,0xcd)==0xbcd);
    PadPumpAdc a=padScAdc(2400,1600,3200,60);
    assert(a.vbus==9000 && a.ibus==3000 && a.vbat==4000 && a.dieDeciC==300);
    PadSvoocInputs p={true,true,true,true,false,50,250,4000,{a,a},false};
    assert(padPumpPowerMw(p.leg)==54000 && padVoocCeiling(&p)==61);
    p.leg[0].vbus=p.leg[1].vbus=8150;
    PadSvoocState s;
    memset(&s,0,sizeof s);
    s.challenge = 0x1234;
    assert(padVoocStep(&s,&p,0xa8,2) && s.reply==0x3002 && !s.allowed);
    assert(send(&s,&p,5) && s.reply==0x2802 && send(&s,&p,2) && send(&s,&p,12));
    assert(send(&s,&p,12) && send(&s,&p,0));
    PadSvoocState bad=s;
    for (int i=3;i>=0;i--) {
        unsigned nibble=(0x2468>>(4*i))&15;
        assert(send(&s,&p,nibble));
        assert(send(&bad,&p,nibble^2)==(i!=0));
    }
    assert(s.checked && !bad.checked && send(&s,&p,13));
    const unsigned rows[]={15,104,15,44,15,10};
    for (int i=0;i<6;i++) {
        assert(!s.curveSent && send(&s,&p,0) && s.reply==padVoocWire(rows[i],false));
    }
    assert(padVoocIdentified(&s) && send(&s,&p,4) && !s.allowed);
    bad=s;
    assert(!send(&bad,&p,2));
    s.buckReady=true;
    assert(send(&s,&p,4) && s.allowed && s.reply==0x7002 && s.predata==0x2002);
    assert(padVoocStep(&s,&p,0x44,2) && s.reply==0x3801);
    assert(s.model==0x2c && send(&s,&p,1) && s.predata);
    assert(send(&s,&p,2) && s.phase==PadVoocRun && !s.code);
    for (unsigned j=0;j<100;j++) assert(send(&s,&p,3) && s.code==(j<17 ? 10+3*j : 61));
    for (unsigned i=0;i<2;i++) {
        PadSvoocInputs q=p;
        q.leg[i].dieDeciC=850; assert(padVoocCeiling(&q)==30);
        q.leg[i].dieDeciC=950; assert(!padVoocCeiling(&q));
        q=p; q.leg[1-i].ibus=1000;
        q.leg[i].ibus=4200; assert(padVoocCeiling(&q)==30);
        q.leg[i].ibus=4201; assert(!padVoocCeiling(&q));
        q=p; q.leg[i].vbat=4455; assert(!padVoocCeiling(&q));
    }
    for (unsigned i=0;i<10;i++) {
        PadSvoocInputs q=p;
        switch (i) {
            case 0: q.wall=false; break;
            case 1: q.limitOk=false; break;
            case 2: q.fresh=false; break;
            case 3: q.dual=false; break;
            case 4: q.fault=true; break;
            case 5: q.tempDeciC=150; break;
            case 6: q.tempDeciC=450; break;
            case 7: q.cellMv=4455; break;
            case 8: q.leg[1].ibus=3101; break;
            case 9: q.leg[1].vbus=11001; break;
        }
        PadSvoocState t=s;
        assert(!send(&t,&q,3) && t.phase==PadVoocGiveBack && !t.code && !send(&t,&p,3));
    }
    p.tempDeciC=381; assert(send(&s,&p,3) && s.code==30);
    assert(!padVoocStep(&s,&p,0x86,0x42));
    memset(&s,0,sizeof s);
    assert(send(&s,&p,4) && send(&s,&p,5) && send(&s,&p,7) && !send(&s,&p,7));
    memset(&s,0,sizeof s); assert(!send(&s,&p,3));
}
int main(void) { rpmh(); smem(); park(); ports(); charge(); return 0; }
"""


# Exercise the production GLINK decision and its command queue. The fake bus
# separates acknowledgements from measurements, including across a reconnect.
GLINK = r"""
#include "PadBattery.h"
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include <cassert>
constexpr unsigned kUsbSet=0x33, kUsbPropIcl=5, kBatterySet=0x31, kBattPropFv=8;
constexpr unsigned kBattPropPdConfig=25, kBattPropQcConfig=26, kBattPropChgEnable=24, kHvIdle=0, kMillisecondScale=1;
struct SetCmd { uint32_t op,id,value; };
struct Session {
    PadChargerState chg;
    SetCmd activeCmd, cmdQueue[16];
    uint8_t cmdHead,cmdTail;
    bool changed,cmdWaiting,otgOnline,otgInitPending,weSuspendedCharger,bypassActive,fastPollNeeded;
    uint32_t fastPollMs;
    @FIELDS@
};
unsigned generation=1, partner=1u<<19;
int fastchgEnabled=1;
extern int opd2404_charge_limit_pct __attribute__((weak));
bool data, dp, live, available=true, identified;
bool opd2404_svooc_retry() {return true;}
uint64_t now=200;
uint64_t mach_absolute_time() {return now;}
void clock_interval_to_deadline(unsigned t,unsigned,uint64_t *d) {*d=now+t;}
void absolutetime_to_nanoseconds(uint64_t t,uint64_t *n) {*n=t*1000000;}
#define OPTIONAL __attribute__((weak))
OPTIONAL bool qcom_ucsi_connection(uint32_t *g,uint32_t *st);
OPTIONAL bool opd2404_usb_active();
OPTIONAL bool opd2404_usb_device_enumerated();
OPTIONAL bool opd2404_dp_is_active();
OPTIONAL bool opd2404_sc8547_eval_policy(int,int,uint8_t,uint32_t,uint32_t);
bool opd2404_svooc_stopped(bool) {return !live;}
bool opd2404_svooc_available() {return available && !live;}
bool opd2404_svooc_update(const PadSvoocInputs *in,PadChargerState *out) {
    live=in && in->dual && in->wall && in->fresh && in->limitOk;
    if (out) out->voocIdentified = live && identified;
    if (live && in->buckReady) {out->mode=PadModeSupervooc; out->pumpIbusMa=3000; out->adapterRatedWatts=67;}
    return live;
}
@CONTROL@
int opd2404_charge_limit_pct=80;
OPTIONAL bool qcom_ucsi_connection(uint32_t *g,uint32_t *st) {*g=generation; *st=partner; return true;}
OPTIONAL bool opd2404_usb_active() {return true;}
OPTIONAL bool opd2404_usb_device_enumerated() {return data;}
OPTIONAL bool opd2404_dp_is_active() {return dp;}
OPTIONAL bool opd2404_sc8547_eval_policy(int,int,uint8_t,uint32_t,uint32_t) {return true;}
static PadBatteryReading wall() {
    PadBatteryReading r{};
    r.valid=(1u<<FieldCount)-1;
    auto *v=r.value;
    v[Online]=v[Present]=v[Status]=1; v[Capacity]=5500;
    v[Temperature]=2500; v[Voltage]=3900000; v[UsbVoltage]=5000000;
    v[UsbLimit]=1000000; v[AdapterType]=2; v[BatteryVoltageMax]=4455000;
    return r;
}
static void request(Session &s, PadBatteryReading &r) {
    s.pollStart=100;
    assert(pumpControl(&s,r,false) && s.pumpAttempt && !live);
    assert(s.cmdTail==2 && s.cmdQueue[0].value==1000000 && s.cmdQueue[1].value==4455000);
    s.activeCmd=s.cmdQueue[0]; s.cmdHead=s.cmdTail;
    identified=false;
    pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && live && !s.pumpIcl && s.cmdTail==2);
    identified=true;
    assert(pumpControl(&s,r,false) && live && s.pumpIcl && s.cmdTail==3);
    assert(s.cmdQueue[2].id==kUsbPropIcl && s.cmdQueue[2].value==0);
    live=false;
    s.activeCmd=s.cmdQueue[2]; s.cmdHead=s.cmdTail;
    r.value[UsbLimit]=0;
    assert(pumpControl(&s,r,false) && !live);
}
int main() {
    for (int mode=0;mode<9;mode++) {
        Session s{}; s.pollStart=100; auto r=wall();
        data=mode==0; dp=mode==1; available=mode!=2;
        if (mode==3) r.value[Capacity]=8000;
        if (mode==4) r.value[Temperature]=4500;
        if (mode==5) r.valid &= ~(1u<<AdapterType);
        if (mode==6) r.value[AdapterType]=17;
        if (mode==7) r.value[Current]=-13500001;
        assert(!pumpControl(&s,r,mode==8) && !s.cmdTail && !live);
    }
    {
        Session t{}; t.pollStart=100; auto wallPd=wall();
        wallPd.value[AdapterType]=6; wallPd.value[AdapterSubtype]=2;
        wallPd.value[UsbVoltage]=9000000; wallPd.value[UsbMax]=3000000;
        assert(pumpControl(&t,wallPd,false) && t.cmdTail==2 && !t.pumpAttempt);
        assert(t.cmdQueue[1].id==kBattPropPdConfig && t.cmdQueue[1].value==5000);
        t.cmdHead=t.cmdTail; wallPd.value[UsbVoltage]=5000000;
        assert(pumpControl(&t,wallPd,false) && t.cmdQueue[2].value==2000000);
        t.activeCmd=t.cmdQueue[2]; pumpAck(&t,false);
        assert(!t.pumpAttempt && !live);
    }
    {
        Session t{}; auto r=wall();
        t.pumpGeneration=generation;
        for (unsigned retry=0;retry<3;++retry) {
            t.chg.voocFault=PadVoocTimeout;
            pumpStop(&t);
            if (retry==2) { assert(!t.retryAt && t.pumpFailed); break; }
            assert(t.retryAt==now+(1000u<<retry));
            now=t.retryAt-1; t.pollStart=now-1;
            assert(!pumpControl(&t,r,false) && t.pumpFailed);
            ++now;
            assert(pumpControl(&t,r,false) && t.pumpAttempt && !t.retryAt);
            assert(t.chg.voocRetries==retry+1);
            t.cmdHead=t.cmdTail;
        }
        now=200;
    }
    for (int mode=0;mode<8;mode++) {
        Session s{}; auto r=wall(); request(s,r);
        pumpAck(&s,mode!=0);
        if (mode==1) r.value[BatteryVoltageMax]=4456000;
        if (mode==2) r.valid &= ~(1u<<BatteryVoltageMax);
        if (mode==3) generation++;
        if (mode==4) s.chg.cmdErr++;
        if (mode==5) r.value[Temperature]=4500;
        if (mode==6) r.value[UsbLimit]=500000;
        if (mode==7) r.value[UsbCurrent]=3001;
        pumpControl(&s,r,false);
        assert(!live && s.pumpFailed && !s.pumpAttempt);
    }
    Session s{}; auto r=wall(); request(s,r); pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && live && s.chg.mode==9 && s.chg.adapterRatedWatts==67);
    s.prepareSleep=true; r.value[UsbVoltage]=8300000;
    assert(pumpControl(&s,r,false) && !live && !s.sleepSafe && s.cmdTail==3);
    r.value[UsbVoltage]=5000000;
    assert(pumpControl(&s,r,false) && !s.sleepSafe && s.cmdQueue[3].value==500000);
    s.activeCmd=s.cmdQueue[3]; s.cmdHead=s.cmdTail; pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && !s.sleepSafe);
    s.cmdHead=s.cmdTail; r.value[UsbLimit]=500000;
    assert(pumpControl(&s,r,false) && s.sleepSafe && !s.pumpIcl);
    s={}; r=wall(); request(s,r); pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && live);
    assert(pumpControl(&s,r,true) && !live);
    r.value[UsbVoltage]=r.value[Online]=0;
    s.activeCmd=s.cmdQueue[3]; s.cmdHead=s.cmdTail; pumpAck(&s,true);
    pumpControl(&s,r,false);
    assert(!s.recovering && !s.pumpIcl);
    s={}; r=wall(); request(s,r); pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && live);
    r.value[Capacity]=8000; r.value[ChargerEnabled]=1;
    assert(pumpControl(&s,r,false) && !live && s.weSuspendedCharger);
    assert(s.cmdQueue[3].id==kBattPropChgEnable && !s.cmdQueue[3].value);
    s.cmdHead=s.cmdTail; r.value[Online]=r.value[UsbVoltage]=0;
    assert(pumpControl(&s,r,true) && s.cmdQueue[4].value==500000);
    s.activeCmd=s.cmdQueue[4];s.cmdHead=s.cmdTail;pumpAck(&s,true);
    pumpControl(&s,r,true);
    assert(!s.pumpIcl && !s.recovering);
    s={}; r=wall(); r.value[UsbLimit]=0; s.pollStart=100;
    assert(pumpControl(&s,r,false) && s.recovering && s.cmdQueue[0].value==500000);
}
"""


PHY = r"""
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include <cassert>
constexpr unsigned kIOPMDriverAssertionCPUBit=1,kIOPMDriverAssertionLevelOn=255,kMillisecondScale=1;
bool asserted,held,routed,data;
unsigned now,generation,failedLeg=2;
uint8_t regs[2][256];
struct IOService {
    static IOService *getPMRootDomain() {static IOService root;return &root;}
    unsigned createPMAssertion(int,int,IOService *,const char *) {asserted=true;return 1;}
    void releasePMAssertion(unsigned) {asserted=false;}
};
void opd2404_cpuidle_latency_hold(uint32_t latency) {assert(latency<=44);held=true;}
void opd2404_cpuidle_latency_release() {held=false;}
bool opd2404_wcd_route_dpdm(bool on) {routed=on;return true;}
bool opd2404_wcd_pump_owned() {return routed;}
bool applyPdqcLocked() {return !routed;}
void IOSleep(unsigned t) {now+=t;}
uint64_t mach_absolute_time() {return now;}
void clock_interval_to_deadline(unsigned t,unsigned,uint64_t *d) {*d=now+t;}
bool scReadReg(unsigned i,uint8_t reg,uint8_t &v) {v=regs[i][reg];return i!=failedLeg;}
bool scWriteReg(unsigned i,uint8_t reg,uint8_t v) {
    if (i==failedLeg) return false;
    if (reg==7 && (v&128))
        assert(held && routed && asserted && !data && regs[i][0]==0x2e &&
               regs[i][5]==0x2a && regs[i][9]==0x13);
    regs[i][reg]=v;
    return true;
}
bool tear;
bool scReadWord(unsigned i,uint8_t reg,uint16_t &w) {
    w=regs[i][reg]|(regs[i][reg+1]<<8);
    if (tear && reg==0x15) ++regs[i][reg];
    return i!=failedLeg;
}
bool scWriteWord(uint8_t reg,uint16_t w) {
    return scWriteReg(0,reg,uint8_t(w)) && scWriteReg(0,reg+1,uint8_t(w>>8));
}
void phyInterruptEnable(bool) {}
extern int opd2404_charge_limit_pct __attribute__((weak));
#define OPTIONAL __attribute__((weak))
OPTIONAL bool opd2404_usb_active();
OPTIONAL bool opd2404_usb_device_enumerated();
OPTIONAL bool opd2404_dp_is_active();
OPTIONAL bool qcom_ucsi_connection(uint32_t *,uint32_t *);
OPTIONAL bool qcom_ucsi_power_source();
struct Sim {
    bool ready=true, present[2]={true,true};
    uint32_t activePowerMw=0, activeSessionPeakMw=0, peakPowerMw=0;
    @STATE@
} gSc;
@DRIVER@
int opd2404_charge_limit_pct=80;
bool opd2404_usb_active() {return true;}
bool opd2404_usb_device_enumerated() {return data;}
bool opd2404_dp_is_active() {return false;}
bool qcom_ucsi_power_source() {return false;}
bool qcom_ucsi_connection(uint32_t *gen,uint32_t *st) {*gen=generation; *st=1u<<19; return true;}
void adc(unsigned leg,unsigned addr,unsigned raw) {
    regs[leg][addr]=raw>>8; regs[leg][addr+1]=raw&255;
}
bool tick(unsigned cmd) {
    regs[0][0x2e]=0x80|(cmd<<1);
    regs[0][0x2f]=cmd ? 2 : 0;
    if (!serviceLocked()) {giveBackLocked();return false;}
    return true;
}
int main() {
    failedLeg=2; regs[0][9]=kScWatchdog;
    PadPumpAdc sample{};
    adc(0,0x15,1023);
    assert(sampleLeg(0,sample));
    tear=true;
    assert(!sampleLeg(0,sample));
    tear=false;
    for (unsigned i=0;i<13;i++) {
        failedLeg=2;
        now=0; data=false; gSc=Sim{}; memset(regs,0,sizeof regs);
        for (unsigned j=0;j<2;j++) {
            adc(j,0x15,1334); adc(j,0x1b,3200); adc(j,0x1f,60);
        }
        gSc.input.wall=gSc.input.fresh=gSc.input.limitOk=gSc.input.dual=true;
        gSc.input.soc=50; gSc.input.tempDeciC=250; gSc.input.cellMv=4000;
        gSc.gaugeUntil=900; gSc.workerStarted=true;
        assert(beginLocked() && !gSc.pumps && asserted && held && routed);
        if (i == 11) {
            adc(0,0x15,2400); adc(1,0x15,2400); now+=25;
            assert(!tick(4) && gSc.fault==PadVoocProtection && !gSc.pumps);
            continue;
        }
        assert(tick(4) && tick(5) && tick(2) && tick(12) && tick(12));
        for (unsigned j=0;j<5;j++) {
            regs[0][0x2e]=0x80 | ((j==4 ? 2 : 0)<<1);
            regs[0][0x2f]=2;
            assert(serviceLocked());
        }
        assert(gSc.phy.checked && tick(13));
        for (int j=0;j<6;j++) assert(tick(1));
        assert(tick(4) && !gSc.phy.allowed && !gSc.pumps);
        gSc.input.buckReady=true;
        assert(tick(4) && gSc.phy.allowed && regs[0][0x31]==2 && regs[0][0x32]==0x20);
        assert(tick(2) && !gSc.pumps);
        adc(0,0x15,2174); adc(1,0x15,2174);
        assert(tick(2) && gSc.pumps && regs[0][7]==0x84 && regs[1][7]==0x85);
        for (int n=0;n<20;n++) assert(tick(3));
        assert(gSc.phy.code==61);
        adc(0,0x13,1600); adc(1,0x13,1600); now+=205;
        if (i == 10) {
            assert(!tick(3) && gSc.fault==PadVoocProtection && !gSc.pumps);
            continue;
        }
        regs[0][0x06]=4;
        assert(tick(3) && gSc.activePowerMw>48000 && gSc.feedAt>now);
        now+=45;
        switch (i) {
            case 0: adc(1,0x1f,170); assert(tick(3) && gSc.phy.code==30);
                    now+=41; adc(1,0x1f,190); break;
            case 1: adc(0,0x13,2241); break;
            case 2: data=true; break;
            case 3: ++generation; break;
            case 4: now+=651; break;
            case 5: gSc.input.soc=80; break;
            case 6: regs[1][9]=0; break;
            case 7: failedLeg=0; break;
            case 8: regs[0][0x0f]=0x40; break;
            case 9: adc(1,0x1f,170); assert(tick(0)); now+=101; break;
            case 12: gSc.input.tempDeciC=400; assert(tick(3) && gSc.phy.code==30); now+=101; break;
        }
        assert(!tick(0) && !gSc.pumps && !gSc.session && !routed && !asserted && !held);
        assert(!(regs[1][7]&128) && gSc.giveBack);
        if (i==7) assert(gSc.stopFailed && regs[0][9]==0x13);
        else assert(!(regs[0][7]&128) && !gSc.stopFailed);
    }
}
"""


class PowerSleepTest(unittest.TestCase):
    def compile_run(self, compiler, standard, suffix, source=HOST):
        if not shutil.which(compiler):
            self.skipTest(f"missing {compiler}")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / ("host" + suffix)
            exe = Path(tmp) / "host.exe"
            src.write_text(source, encoding="utf-8")
            subprocess.run([compiler, "-std=" + standard, "-Wall", "-Wextra", "-Werror",
                            "-I", str(ROOT / "package"), str(src), "-o", str(exe)],
                           check=True, cwd=tmp)
            subprocess.run([str(exe)], check=True, cwd=tmp, timeout=10)

    def test_headers_c11(self):
        self.compile_run(os.environ.get("CC", "cc"), "c11", ".c")

    def test_headers_cpp17(self):
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp")

    def test_dual_pump_worker(self):
        driver = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf-8")
        state = driver[driver.index("bool workerStarted"):driver.index("bool present[2]")]
        state = state.replace("IOPMDriverAssertionID", "unsigned")
        control = driver[driver.index("bool portClear()"):driver.index("void phyWorker(")]
        code = PHY.replace("@STATE@", state).replace("@DRIVER@", control)
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp", code)

    def test_glink_handoff(self):
        driver = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        control = driver[driver.index("bool enqueueSetCmd("):driver.index("void evaluateFastCharge(")]
        fields = driver[driver.index("bool pumpIcl,"):driver.index("pumpErrors, pumpGeneration;")
                        + len("pumpErrors, pumpGeneration;")]
        code = GLINK.replace("@FIELDS@", fields).replace("@CONTROL@", control)
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp", code)

    def test_sleep_patches(self):
        for rel in ("xnu/opd2404-platform-sleep.patch", "armcpu/opd2404-spi-ipi-routes.patch"):
            patch = ROOT / "patches" / rel
            with tempfile.TemporaryDirectory() as tmp:
                stats = subprocess.check_output(["git", "apply", "--numstat", str(patch)], cwd=tmp)
                self.assertRegex(stats, rb"\d+\s+\d+\s+\S+")
            added = "\n".join(line[1:] for line in patch.read_text(encoding="utf-8").splitlines()
                              if line.startswith("+") and not line.startswith("+++"))
            if rel.startswith("xnu"):
                self.assertRegex(added, r"arm64_platform_sleep_hook\s*!=\s*NULL")
                self.assertIn("opd2404_sleep_ready", added)
                self.assertIn("opd2404-no-sleep", added)
                self.assertRegex(added, r"gSleepDisabledFlag\s*=\s*0")
            else:
                self.assertIn("opd2404_sleep_can_wait", added)
                self.assertIn("should_wake", added)
        board = (ROOT / "board.toml").read_text(encoding="utf-8")
        self.assertRegex(board, re.compile(r"^\s*sleep-disabled\s*=\s*1\b", re.M))

    def test_storage_and_battery_contracts(self):
        ufs = (ROOT / "package/PadUfsSleepPark.inc").read_text(encoding="utf-8")
        self.assertNotRegex(ufs, r"hostWrite\s*\(\s*0x18\b")
        for token in ("padSleepUic (0x17)", "padSleepUic (0x18)", "gPadMcq.coherentRings = false",
                      "opd2404_ufs_coherent_enable, 0", "padMcqSleepIdle"):
            self.assertIn(token, ufs)
        battery = (ROOT / "package/PadBattery.cpp").read_text(encoding="utf-8")
        for key in ("PumpVbusMV", "PumpIbusMA", "AdapterRatedWatts", "PowerTelemetryData",
                    "SystemVoltageIn", "SystemCurrentIn", "SystemPowerIn", "BatteryPower"):
            self.assertIn(f'"{key}"', battery)


if __name__ == "__main__":
    unittest.main()
