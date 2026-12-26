// Types of the TCP flow hand-off (flow_table, flow_stamper): what identifies a flow, its state,
// and how its app counter (the Order Token) is laid out.

`default_nettype none

package flow_pkg;

    // The retransmit ring (retx_ring): slots, and 8-byte words per slot (the header, then the frame).
    localparam int unsigned RETX_SLOTS      = 128;
    localparam int unsigned RETX_SLOT_WORDS = 32;

    // Which host write a flow_table write is.
    typedef enum logic [3:0] {
        F_LOCAL_IP  = 4'd0,   // value[31:0]
        F_REMOTE_IP = 4'd1,   // value[31:0]
        F_PORTS     = 4'd2,   // value[31:16] local, value[15:0] remote
        F_SEQ       = 4'd3,   // value[31:0], the next sequence number to send
        F_ACK       = 4'd4,   // value[31:0]
        F_IP_ID     = 4'd5,   // value[15:0], the next IPv4 identification
        F_CTR       = 4'd6,   // value[63:0], the app counter (BCD digits for decimal)
        F_CTR_CFG   = 4'd7,   // ctr_cfg_t in value[$bits(ctr_cfg_t)-1:0]
        F_ENABLE    = 4'd8    // value[0]: the entry takes part in lookups
    } field_t;

    typedef enum logic [1:0] {
        CTR_BIN = 2'd0,       // big-endian binary, width bytes
        CTR_DEC = 2'd1,       // ASCII decimal, width digits (the value holds BCD digits)
        CTR_HEX = 2'd2        // ASCII upper-case hex, width digits
    } ctr_fmt_t;

    // Where the app counter goes: at offset in the TCP payload, in frames whose payload byte
    // type_off is type_val (or every frame with a payload long enough, without type_en).
    typedef struct packed {
        ctr_fmt_t    fmt;
        logic [4:0]  width;    // bytes: 1..8 for binary, 1..16 for ASCII; 0: no counter
        logic [15:0] offset;
        logic        type_en;
        logic [15:0] type_off;
        logic [7:0]  type_val;
    } ctr_cfg_t;

    typedef struct packed {
        logic [31:0] local_ip;
        logic [31:0] remote_ip;
        logic [15:0] local_port;
        logic [15:0] remote_port;
    } flow_key_t;

    typedef struct packed {
        logic        enable;
        logic        fpga;     // the FPGA owns SEQ, IP ID and the counter
        flow_key_t   key;
        logic [31:0] seq;
        logic [31:0] ack;
        logic [15:0] ip_id;
        logic [63:0] ctr;
        ctr_cfg_t    cfg;
        logic        wrapped;  // the counter stepped past its last value (a token would repeat)
    } flow_t;

endpackage

`default_nettype wire
