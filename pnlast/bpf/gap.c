// Chaos Box: exact frame gaps. Attached to the outgoing side of a bridge port (tc clsact egress).
//
// It stays on both bridge ports as long as the program on the box runs, switched off (n = 0). Putting
// a filter on a port while traffic passes can cost a frame (seen on kernel 7.0), so a disturbance
// only writes the small table below and nothing on the port changes when it starts or stops.
//
// For every flow of cyclic PROFINET frames (sender MAC + FrameID, per port) it deletes the next
// N frames each time the program on the box raises the "event number". That gives what the
// analyzer counts: N frames in a row missing, M times per hour. Everything else passes untouched:
// alarms, DCP, LLDP, ARP, IP. The test frames of the bench loop (ethertype 0x88B5) count as a flow.
//
// Build (the built file gap.o is kept in the repo, so the box needs no compiler):
//   clang -O2 -g -target bpf -I/usr/include/x86_64-linux-gnu -c gap.c -o gap.o
#include <linux/bpf.h>
#include <linux/pkt_cls.h>

#define SEC(name) __attribute__((section(name), used))

static void *(*bpf_map_lookup_elem)(void *map, const void *key) = (void *)1;
static long (*bpf_map_update_elem)(void *map, const void *key, const void *value, __u64 flags) = (void *)2;

// event number, frames to delete per flow and event, and the ports (ifindex) the event is for (0 = not used)
struct cfg { __u32 gen; __u32 n; __u32 port[2]; };
struct flow_key { __u32 ifindex; __u8 mac[6]; __u16 frame_id; };
struct flow { __u32 gen; __u32 left; };

// Maps in the form libbpf reads (needs -g for the type information). "pinning 1" = by name:
// tc puts them under /sys/fs/bpf/tc/globals/<name>, where the program on the box finds them.
#define __uint(name, val) int (*name)[val]
#define __type(name, val) typeof(val) *name

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct cfg);
    __uint(pinning, 1);
} cb_gap_cfg SEC(".maps");

struct {                                       // [0] frames deleted, [1] cyclic frames seen
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 2);
    __type(key, __u32);
    __type(value, __u64);
    __uint(pinning, 1);
} cb_gap_stat SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_LRU_HASH);
    __uint(max_entries, 4096);
    __type(key, struct flow_key);
    __type(value, struct flow);
    __uint(pinning, 1);
} cb_gap_flow SEC(".maps");

static __attribute__((always_inline)) void count(__u32 idx)
{
    __u64 *v = bpf_map_lookup_elem(&cb_gap_stat, &idx);
    if (v)
        __sync_fetch_and_add(v, 1);
}

SEC("tc")
int cb_gap(struct __sk_buff *skb)
{
    void *data = (void *)(long)skb->data, *end = (void *)(long)skb->data_end;
    unsigned char *p = data;
    __u32 off = 14, zero = 0;
    __u16 proto, fid = 0;

    if (data + 20 > end)
        return TC_ACT_OK;
    proto = (__u16)(p[12] << 8 | p[13]);
    if (proto == 0x8100) {                       // VLAN tag still in the frame
        proto = (__u16)(p[16] << 8 | p[17]);
        off = 18;
    }
    if (proto == 0x8892) {                       // PROFINET real time
        fid = (__u16)(p[off] << 8 | p[off + 1]);
        if (fid < 0x0100 || fid > 0xFBFF)        // only cyclic data: not alarms, DCP, PTCP
            return TC_ACT_OK;
    } else if (proto != 0x88B5) {
        return TC_ACT_OK;
    }
    count(1);

    struct cfg *c = bpf_map_lookup_elem(&cb_gap_cfg, &zero);
    if (!c || c->n == 0)
        return TC_ACT_OK;
    if (skb->ifindex != c->port[0] && skb->ifindex != c->port[1])
        return TC_ACT_OK;                        // loaded on this port, but the event is for the other direction

    struct flow_key k = {};
    k.ifindex = skb->ifindex;
    __builtin_memcpy(k.mac, p + 6, 6);
    k.frame_id = fid;

    struct flow *f = bpf_map_lookup_elem(&cb_gap_flow, &k);
    if (!f) {
        struct flow nf = { .gen = c->gen, .left = c->n - 1 };
        bpf_map_update_elem(&cb_gap_flow, &k, &nf, 0);
        count(0);
        return TC_ACT_SHOT;
    }
    if (f->gen != c->gen) {
        f->gen = c->gen;
        f->left = c->n;
    }
    if (f->left > 0) {
        f->left--;
        count(0);
        return TC_ACT_SHOT;
    }
    return TC_ACT_OK;
}

char _license[] SEC("license") = "GPL";
