#!/usr/bin/env python3
"""
GPU 之间 P2P 路径判定的单元测试（离线），覆盖 make_fixture.py 的场景没有涉及的情况：
  - 把 GPU 对压缩成文字；
  - ACS 控制寄存器：没有这项功能、读不到、硬件返回坏数据；
  - 虚拟机、MIG、型号混插、消费级显卡、NVLink 不通、旧内核、读不到 PCIe 设备树时的路径和告警级别。
"""
import importlib.util
import os
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hc, fx = load('gpu_check', '../gpu_check.py'), load('make_fixture', 'make_fixture.py')
bad, total = [], [0, 0, 0]


def check(kind, what, got, want):
    total[kind] += 1
    if got != want:
        bad.append('%s：得到 %r，应为 %r' % (what, got, want))


# ---- GPU 对的文字
full = [(a, b) for a in range(8) for b in range(8) if a < b]
DGX1 = [(0, 1), (0, 2), (0, 3), (0, 4), (1, 2), (1, 3), (1, 5), (2, 3), (2, 6), (3, 7), (4, 5), (4, 6), (4, 7), (5, 6), (5, 7),
        (6, 7)]         # DGX-1 的混合立方网格：有 NVLink 直连的 GPU 对
for pairs, want in (
        (full, 'GPU 0-7 之间'), ([(2, 5)], 'GPU 2,5 之间'),
        ([p for p in full if p[0] // 4 == p[1] // 4], 'GPU 0-3 之间、4-7 之间'),
        ([p for p in full if p[0] // 4 != p[1] // 4], 'GPU 0-3 与 4-7 之间'),
        ([p for p in full if p[0] // 2 != p[1] // 2], 'GPU 0-1 / 2-3 / 4-5 / 6-7 各组之间'),
        ([(0, 1), (1, 2), (2, 3)], 'GPU 0 与 1、1 与 2、2 与 3 之间'),
        (DGX1, 'GPU 0 与 1、0 与 2、0 与 3、0 与 4、1 与 2、1 与 3、1 与 5、2 与 3 等 16 对之间')):
    check(0, 'pair_text', hc.pair_text(pairs), want)


# ---- ACS 控制寄存器
def caps(*items):
    """扩展配置空间：items 是 (位置, 能力 ID, 下一项的位置, ACS 控制寄存器)"""
    cfg = bytearray(4096)
    for pos, cap, nxt, ctrl in items:
        struct.pack_into('<IHH', cfg, pos, nxt << 20 | 1 << 16 | cap, 0, ctrl)
    return bytes(cfg)


with tempfile.TemporaryDirectory() as root:
    hc.G.sysroot = root
    check(1, 'ACS：没有这个设备', hc.read_acs_ctrl('0000:01:00.0'), None)
    for name, cfg, want in (
            ('有 ACS', caps((0x100, 0x01, 0x148, 0), (0x148, 0x0d, 0, 0x1d)), 0x1d),
            ('有其它能力，没有 ACS', caps((0x100, 0x01, 0x148, 0x1d), (0x148, 0x19, 0, 0x1d)), 0),
            ('没有扩展能力', bytes(4096), 0),
            ('普通用户只能读前 64 字节', bytes(64), None),
            ('设备没有响应', b'\xff' * 4096, None),
            ('链表成环', caps((0x100, 0x01, 0x148, 0), (0x148, 0x19, 0x100, 0)), None)):
        fx.wr(root + '/sys/bus/pci/devices/0000:01:00.0/config', cfg)
        check(1, 'ACS：' + name, hc.read_acs_ctrl('0000:01:00.0'), want)


# ---- 路径和告警级别：两张 GPU，默认是裸机上的两张 H100 PCIe
OK, INFO, WARN = [], ['提示'], ['警告']
NOACS = (0x01, 0x01)        # 只开了 Source Validation，不影响 P2P
SXM, PRO, GF = {'devid': 0x2330}, {'devid': 0x2230}, {'devid': 0x2684}      # H100 SXM5、RTX A6000、RTX 4090
MIG = {'smi': {'mig': 'Enabled'}}
NVSW = {'vendor': 0x10de, 'device': 0x22a3, 'cls': 0x068000}
DOWN = {'devid': 0x2330, 'nvl': dict(total=18, active=0, inactive=list(range(18)), speeds=[], errors=None)}


def judge(label, st, a, b, virt='none', nvsw=False, acs=None, iommu=''):
    """label：nvidia-smi topo -m 里的连接方式；st：NVML 的 P2P 状态；acs：两张卡在同一个 PCIe Switch 下，值是两个下行口的 ACS 设置
    （不给就当作读不到 PCIe 设备树）；iommu：IOMMU 模式，'' 表示没有启用"""
    with tempfile.TemporaryDirectory() as root:
        hc.G.sysroot, hc.G.is_root, hc.Findings.items = root, True, []
        gpus, up = [], ['pci0000:10', '0000:10:01.0', '0000:11:00.0']
        if acs is not None:
            fx.pcie_port(root, up[1], up[:1])
            fx.pcie_port(root, up[2], up[:2])
        for i, extra in enumerate((a, b)):
            g = dict(dict(bdf='0000:%02x:00.0' % (0x20 + i), idx=i, devid=0x2331, smi={'mig': 'Disabled'}, nvml=None, nvl=None,
                          pci={'numa': 0}), **extra)
            g['db'] = hc.GPU_DB[g['devid']]
            gpus.append(g)
            if acs is not None:
                port = '0000:12:%02x.0' % i
                fx.pcie_port(root, port, up, acs=acs[i])
                base = fx.pci_dev(root, g['bdf'], 0x10de, g['devid'], 0x030200, 0x10de, 0, 0, '', 16, '', 16, up=up + [port])
                if iommu != '':
                    fx.iommu_group(root, base, i, iommu)
        ctx = dict(gpus=gpus, sys={'virt': virt}, pci={'0000:05:00.0': NVSW} if nvsw else {},
                   topo={'rows': {'GPU0': {'GPU1': label}} if label else {}},
                   nvml={'p2p': {} if st is None else {frozenset(g['bdf'] for g in gpus): st}})
        ctx['p2p'] = hc.p2p_paths(ctx)
        hc.evaluate_p2p(ctx)
        return ctx['p2p']['paths'][(0, 1)], [hc.LEVEL_TEXT[x[1]] for x in hc.Findings.items]


for name, args, kw, want in (
        ('PCIe Switch 直连', ('PIX', 0, {}, {}), dict(acs=NOACS), ('switch', OK)),
        ('NVML 没有答复', ('PIX', None, {}, {}), dict(acs=NOACS), ('switch', OK)),
        ('IOMMU 直通', ('PIX', 0, {}, {}), dict(acs=NOACS, iommu='identity'), ('switch', OK)),
        ('IOMMU 直通，但 ACS 重定向还开着', ('PIX', 0, {}, {}), dict(acs=(0x1d, 0x1d), iommu='identity'), ('acs', WARN)),
        ('只有对端的端口开着 ACS 重定向', ('PIX', 0, {}, {}), dict(acs=(0x01, 0x1d)), ('acs', WARN)),
        ('只开了 P2P Egress Control', ('PIX', 0, {}, {}), dict(acs=(0x20, 0x01)), ('acs', WARN)),
        ('IOMMU 地址转换', ('PIX', 0, {}, {}), dict(acs=NOACS, iommu='DMA'), ('iommu', WARN)),
        ('旧内核读不到 IOMMU 模式', ('PIX', 0, {}, {}), dict(acs=NOACS, iommu=None), ('maybe', INFO)),
        ('读不到 PCIe 设备树，PIX', ('PIX', 0, {}, {}), {}, ('maybe', INFO)),
        ('读不到 PCIe 设备树，NODE', ('NODE', 0, {}, {}), {}, ('cpu', INFO)),
        ('读不到 PCIe 设备树，SYS', ('SYS', 0, {}, {}), {}, ('numa', INFO)),
        ('什么都读不到', ('', None, {}, {}), {}, ('unknown', INFO)),
        ('有 NVLink，读不到互联矩阵', ('', 0, SXM, SXM), dict(acs=NOACS), ('unknown', INFO)),
        ('NVLink', ('NV18', 0, SXM, SXM), dict(nvsw=True), ('nvlink', OK)),
        ('有 NVLink 但驱动不允许 P2P', ('NV18', 5, SXM, SXM), dict(nvsw=True), ('broken', WARN)),
        ('NVLink 不通，退回 PCIe', ('SYS', 0, SXM, SXM), dict(nvsw=True), ('numa', WARN)),
        ('NVLink 不通，驱动也不允许 P2P', ('SYS', 1, SXM, SXM), dict(nvsw=True), ('broken', WARN)),
        ('没有 NVSwitch 的 SXM 机型，NVLink 链路不通', ('SYS', 0, DOWN, DOWN), {}, ('numa', WARN)),
        ('没有 NVSwitch 的 SXM 机型，部分卡之间本来就没有 NVLink', ('SYS', 0, SXM, SXM), {}, ('numa', INFO)),
        ('虚拟机，PCIe', ('PHB', 0, {}, {}), dict(virt='kvm'), ('vm', INFO)),
        ('虚拟机，NVLink', ('NV18', 0, SXM, SXM), dict(virt='kvm'), ('nvlink', OK)),
        ('虚拟机，驱动不允许 P2P', ('PHB', 1, {}, {}), dict(virt='kvm'), ('staged', INFO)),
        ('虚拟机，没有分配 NVLink', ('PHB', 5, DOWN, DOWN), dict(virt='kvm'), ('staged', INFO)),
        ('MIG', ('NV18', 0, dict(SXM, **MIG), SXM), dict(nvsw=True), ('staged', INFO)),
        ('数据中心卡，驱动不允许 P2P', ('PIX', 1, {}, {}), {}, ('refused', WARN)),
        ('专业卡，驱动不允许 P2P', ('PIX', 4, PRO, PRO), {}, ('refused', WARN)),
        ('GPU 不支持', ('PIX', 2, PRO, PRO), {}, ('staged', INFO)),
        ('型号不同', ('PIX', 1, {}, PRO), {}, ('staged', INFO)),
        ('消费级显卡', ('PIX', 1, GF, GF), {}, ('staged', INFO))):
    check(2, name, judge(*args, **kw), want)

for line in bad:
    print(line)
print('%d 种 GPU 对写法、%d 种 ACS 寄存器内容、%d 种路径%s' % (tuple(total) + ('，%d 处问题' % len(bad) if bad else ' 全部通过',)))
sys.exit(1 if bad else 0)
