// The header of every frame slot in the host packet rings (received and to send).

`default_nettype none

package host_pkt_pkg;

    // 128 bits; the length in bytes is in bits [15:0], where ring_reader expects it.
    typedef struct packed {
        logic [63:0] ts_sof;     // received: time the frame started on the line
        logic [37:0] reserved;
        logic        stamp;      // to send: stamp it for its flow, if the card owns the flow
        logic        ctr;        // to send: it carries the flow's counter (with stamp)
        logic [3:0]  flow;       // to send: the flow it belongs to (with stamp)
        logic [1:0]  port;       // received: the line port it came from
        logic        poison;     // to send: send it with a bad FCS
        logic        bad;        // received: bad FCS, or cut short
        logic [15:0] length;     // bytes, FCS not included
    } pkt_hdr_t;

endpackage

`default_nettype wire
