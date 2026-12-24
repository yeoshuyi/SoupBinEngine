// The host commands of lut_banked.

`default_nettype none

package lut_banked_pkg;

    typedef enum logic [1:0] {
        OP_WRITE       = 2'd0,  // write a word of the shadow bank
        OP_READ_SHADOW = 2'd1,
        OP_READ_LIVE   = 2'd2,
        OP_SWAP        = 2'd3   // make the shadow bank live at the next swap_ok
    } op_e;

endpackage

`default_nettype wire
