module top #(
    // --- DFT Parameters ---
    parameter integer IQ_WIDTH = 16,
    parameter integer IQ_WIDTH_FRAC = 14,
    parameter integer WINDOW_WIDTH = 16,
    parameter integer WINDOW_WIDTH_FRAC = 14,
    parameter integer ACCUM_WIDTH = 36,
    parameter integer ACCUM_WIDTH_FRAC = 28,
    parameter integer NUM_BINS = 24,
    
    // --- Oscillator Parameters ---
    parameter integer OSC_WIDTH = 16,
    parameter integer OSC_WIDTH_FRAC = 14,
    parameter integer PHASE_WIDTH = 16,
    
    // --- Power Conversion Parameters ---
    parameter integer POWER_INPUT_WIDTH = 18,
    parameter integer POWER_WIDTH = 8,
    parameter integer POWER_FRAC = 0,
    
    // --- Timing Parameters ---
    parameter integer WINDOW_SIZE = 256,
    parameter integer OSC_LATENCY = 20,
    parameter integer COUNTER_WIDTH = 16,
    parameter integer SAMPLE_COUNT_WIDTH = 16,
    
    // --- Config Bin-Index Width (config_loader format) ---
    parameter integer FREQ_BIN_WIDTH = 5,
    
    // --- Config Loader Parameters ---
    parameter integer CONFIG_DATA_WIDTH = 16,  // Max(PHASE_WIDTH, FREQ_BIN_WIDTH)
    parameter integer TMUX_COUNTER_WIDTH = 5,
    parameter integer CYCLES_PER_SAMPLE = 12
)(
    input  logic clk_i,
    input  logic rst_ni,
    
    // --- Configuration Loading Interface ---
    input  logic [CONFIG_DATA_WIDTH-1:0] s_axis_config_tdata_i,
    input  logic s_axis_config_tvalid_i,
    output logic s_axis_config_tready_o,
    output logic config_valid_o,         // Configuration loaded and ready
    
    // --- Control Interface ---
    input  logic enable_i,
    input  logic clear_i,
    input  logic [COUNTER_WIDTH-1:0] delay_cycles_i,
    
    // --- Data Input (IQ samples + window coefficient) ---
    input  logic sample_valid_i,
    input  logic signed [IQ_WIDTH-1:0] i_sample_i,
    input  logic signed [IQ_WIDTH-1:0] q_sample_i,
    input  logic signed [WINDOW_WIDTH-1:0] window_coeff_i,
    
    // --- Outputs: log power of all bins, per window ---
    // Max / edge finding runs on the APU; the edge detector is no longer part
    // of the core (bandwidth_edge_detector.sv is kept as an optional module).
    output logic [POWER_WIDTH-1:0] db_power_o[NUM_BINS],
    output logic valid_o,                // db_power_o valid (all bins computed)
    output logic busy_o                  // Pipeline busy (accumulating)
);

    //--------------------------------------------------------------------------
    // Internal Signals
    //--------------------------------------------------------------------------
    
    // Configuration arrays from config_loader
    logic [PHASE_WIDTH-1:0] freq_steps[NUM_BINS];
    logic [FREQ_BIN_WIDTH-1:0] freq_bin[NUM_BINS];  // unused since the edge detector moved to the APU
    logic config_valid;
    
    // Spectral Power Estimator Outputs
    logic [POWER_WIDTH-1:0] db_power[NUM_BINS];
    logic dft_valid;
    logic dft_busy;

    localparam integer STAGE1_WIDTH = 24;
    
    //--------------------------------------------------------------------------
    // Module Instantiations
    //--------------------------------------------------------------------------
    
    // 0. Configuration Loader
    config_loader #(
        .PHASE_WIDTH     (PHASE_WIDTH),
        .FREQ_BIN_WIDTH  (FREQ_BIN_WIDTH),
        .NUM_BINS        (NUM_BINS),
        .DATA_WIDTH      (CONFIG_DATA_WIDTH)
    ) u_config_loader (
        .clk_i               (clk_i),
        .rst_ni              (rst_ni),
        .clear_i             (clear_i),
        .s_axis_tdata_i      (s_axis_config_tdata_i),
        .s_axis_tvalid_i     (s_axis_config_tvalid_i),
        .s_axis_tready_o     (s_axis_config_tready_o),
        .freq_steps_o        (freq_steps),
        .freq_bin_o          (freq_bin),
        .config_valid_o      (config_valid)
    );
    
    // 1. Spectral Power Estimator
    (* DONT_TOUCH = "true" *)
    spectral_power_estimator_tmux #(
        .IQ_WIDTH           (IQ_WIDTH),
        .IQ_WIDTH_FRAC      (IQ_WIDTH_FRAC),
        .WINDOW_WIDTH       (WINDOW_WIDTH),
        .WINDOW_WIDTH_FRAC  (WINDOW_WIDTH_FRAC),
        .ACCUM_WIDTH        (ACCUM_WIDTH),
        .ACCUM_WIDTH_FRAC   (ACCUM_WIDTH_FRAC),
        .NUM_BINS           (NUM_BINS),
        .OSC_WIDTH          (OSC_WIDTH),
        .OSC_WIDTH_FRAC     (OSC_WIDTH_FRAC),
        .PHASE_WIDTH        (PHASE_WIDTH),
        .POWER_INPUT_WIDTH  (POWER_INPUT_WIDTH),
        .POWER_WIDTH        (POWER_WIDTH),
        .POWER_FRAC         (POWER_FRAC),
        .WINDOW_SIZE        (WINDOW_SIZE),
        .OSC_LATENCY        (OSC_LATENCY),
        .COUNTER_WIDTH      (COUNTER_WIDTH),
        .SAMPLE_COUNT_WIDTH (SAMPLE_COUNT_WIDTH),
        .TMUX_COUNTER_WIDTH (TMUX_COUNTER_WIDTH),
        .CYCLES_PER_SAMPLE  (CYCLES_PER_SAMPLE),
        .STAGE1_WIDTH       (STAGE1_WIDTH)
    ) u_spectral_power_estimator (
        .clk_i          (clk_i),
        .rst_ni         (rst_ni),
        .enable_i       (enable_i),
        .clear_i        (clear_i),
        .delay_cycles_i (delay_cycles_i),
        .freq_steps_i   (freq_steps),
        .sample_valid_i (sample_valid_i),
        .i_sample_i     (i_sample_i),
        .q_sample_i     (q_sample_i),
        .window_coeff_i (window_coeff_i),
        .db_power_o     (db_power),
        .valid_o        (dft_valid),
        .busy_o         (dft_busy)
    );
    
    //--------------------------------------------------------------------------
    // Output Assignments
    //--------------------------------------------------------------------------
    
    assign config_valid_o = config_valid;

    assign db_power_o = db_power;
    assign valid_o    = dft_valid;
    assign busy_o     = dft_busy;

endmodule