// The events of the MoldUDP64 sequence check, one per packet header.

`default_nettype none

package mold_rx_pkg;

    typedef enum logic [2:0] {
        EV_NEW     = 3'd0,  // in order: the next expected sequence number (or a learned first)
        EV_GAP     = 3'd1,  // ahead of the next expected: messages are missing
        EV_DUP     = 3'd2,  // every message already seen
        EV_OVERLAP = 3'd3,  // the leading messages already seen, the rest new
        EV_LATE    = 3'd4,  // out of order: messages of the session's last gap, come late
        EV_END     = 3'd5,  // end of session (message count 0xFFFF)
        EV_UNKNOWN = 3'd6   // no session entry holds the packet's session name
    } ev_e;

    localparam logic [15:0] END_OF_SESSION = 16'hFFFF;

endpackage

`default_nettype wire
