#include "pose.h"

namespace {
#define DIM 18
#define EDIM 18
#define MEDIM 18
typedef void (*Hfun)(double *, double *, double *);
const static double MAHA_THRESH_4 = 7.814727903251177;
const static double MAHA_THRESH_10 = 7.814727903251177;
const static double MAHA_THRESH_13 = 7.814727903251177;
const static double MAHA_THRESH_14 = 7.814727903251177;

/******************************************************************************
 *                      Code generated with SymPy 1.14.0                      *
 *                                                                            *
 *              See http://www.sympy.org/ for more information.               *
 *                                                                            *
 *                         This file is part of 'ekf'                         *
 ******************************************************************************/
void err_fun(double *nom_x, double *delta_x, double *out_7141969593625333865) {
   out_7141969593625333865[0] = delta_x[0] + nom_x[0];
   out_7141969593625333865[1] = delta_x[1] + nom_x[1];
   out_7141969593625333865[2] = delta_x[2] + nom_x[2];
   out_7141969593625333865[3] = delta_x[3] + nom_x[3];
   out_7141969593625333865[4] = delta_x[4] + nom_x[4];
   out_7141969593625333865[5] = delta_x[5] + nom_x[5];
   out_7141969593625333865[6] = delta_x[6] + nom_x[6];
   out_7141969593625333865[7] = delta_x[7] + nom_x[7];
   out_7141969593625333865[8] = delta_x[8] + nom_x[8];
   out_7141969593625333865[9] = delta_x[9] + nom_x[9];
   out_7141969593625333865[10] = delta_x[10] + nom_x[10];
   out_7141969593625333865[11] = delta_x[11] + nom_x[11];
   out_7141969593625333865[12] = delta_x[12] + nom_x[12];
   out_7141969593625333865[13] = delta_x[13] + nom_x[13];
   out_7141969593625333865[14] = delta_x[14] + nom_x[14];
   out_7141969593625333865[15] = delta_x[15] + nom_x[15];
   out_7141969593625333865[16] = delta_x[16] + nom_x[16];
   out_7141969593625333865[17] = delta_x[17] + nom_x[17];
}
void inv_err_fun(double *nom_x, double *true_x, double *out_2172214215055226729) {
   out_2172214215055226729[0] = -nom_x[0] + true_x[0];
   out_2172214215055226729[1] = -nom_x[1] + true_x[1];
   out_2172214215055226729[2] = -nom_x[2] + true_x[2];
   out_2172214215055226729[3] = -nom_x[3] + true_x[3];
   out_2172214215055226729[4] = -nom_x[4] + true_x[4];
   out_2172214215055226729[5] = -nom_x[5] + true_x[5];
   out_2172214215055226729[6] = -nom_x[6] + true_x[6];
   out_2172214215055226729[7] = -nom_x[7] + true_x[7];
   out_2172214215055226729[8] = -nom_x[8] + true_x[8];
   out_2172214215055226729[9] = -nom_x[9] + true_x[9];
   out_2172214215055226729[10] = -nom_x[10] + true_x[10];
   out_2172214215055226729[11] = -nom_x[11] + true_x[11];
   out_2172214215055226729[12] = -nom_x[12] + true_x[12];
   out_2172214215055226729[13] = -nom_x[13] + true_x[13];
   out_2172214215055226729[14] = -nom_x[14] + true_x[14];
   out_2172214215055226729[15] = -nom_x[15] + true_x[15];
   out_2172214215055226729[16] = -nom_x[16] + true_x[16];
   out_2172214215055226729[17] = -nom_x[17] + true_x[17];
}
void H_mod_fun(double *state, double *out_2808286848722604598) {
   out_2808286848722604598[0] = 1.0;
   out_2808286848722604598[1] = 0.0;
   out_2808286848722604598[2] = 0.0;
   out_2808286848722604598[3] = 0.0;
   out_2808286848722604598[4] = 0.0;
   out_2808286848722604598[5] = 0.0;
   out_2808286848722604598[6] = 0.0;
   out_2808286848722604598[7] = 0.0;
   out_2808286848722604598[8] = 0.0;
   out_2808286848722604598[9] = 0.0;
   out_2808286848722604598[10] = 0.0;
   out_2808286848722604598[11] = 0.0;
   out_2808286848722604598[12] = 0.0;
   out_2808286848722604598[13] = 0.0;
   out_2808286848722604598[14] = 0.0;
   out_2808286848722604598[15] = 0.0;
   out_2808286848722604598[16] = 0.0;
   out_2808286848722604598[17] = 0.0;
   out_2808286848722604598[18] = 0.0;
   out_2808286848722604598[19] = 1.0;
   out_2808286848722604598[20] = 0.0;
   out_2808286848722604598[21] = 0.0;
   out_2808286848722604598[22] = 0.0;
   out_2808286848722604598[23] = 0.0;
   out_2808286848722604598[24] = 0.0;
   out_2808286848722604598[25] = 0.0;
   out_2808286848722604598[26] = 0.0;
   out_2808286848722604598[27] = 0.0;
   out_2808286848722604598[28] = 0.0;
   out_2808286848722604598[29] = 0.0;
   out_2808286848722604598[30] = 0.0;
   out_2808286848722604598[31] = 0.0;
   out_2808286848722604598[32] = 0.0;
   out_2808286848722604598[33] = 0.0;
   out_2808286848722604598[34] = 0.0;
   out_2808286848722604598[35] = 0.0;
   out_2808286848722604598[36] = 0.0;
   out_2808286848722604598[37] = 0.0;
   out_2808286848722604598[38] = 1.0;
   out_2808286848722604598[39] = 0.0;
   out_2808286848722604598[40] = 0.0;
   out_2808286848722604598[41] = 0.0;
   out_2808286848722604598[42] = 0.0;
   out_2808286848722604598[43] = 0.0;
   out_2808286848722604598[44] = 0.0;
   out_2808286848722604598[45] = 0.0;
   out_2808286848722604598[46] = 0.0;
   out_2808286848722604598[47] = 0.0;
   out_2808286848722604598[48] = 0.0;
   out_2808286848722604598[49] = 0.0;
   out_2808286848722604598[50] = 0.0;
   out_2808286848722604598[51] = 0.0;
   out_2808286848722604598[52] = 0.0;
   out_2808286848722604598[53] = 0.0;
   out_2808286848722604598[54] = 0.0;
   out_2808286848722604598[55] = 0.0;
   out_2808286848722604598[56] = 0.0;
   out_2808286848722604598[57] = 1.0;
   out_2808286848722604598[58] = 0.0;
   out_2808286848722604598[59] = 0.0;
   out_2808286848722604598[60] = 0.0;
   out_2808286848722604598[61] = 0.0;
   out_2808286848722604598[62] = 0.0;
   out_2808286848722604598[63] = 0.0;
   out_2808286848722604598[64] = 0.0;
   out_2808286848722604598[65] = 0.0;
   out_2808286848722604598[66] = 0.0;
   out_2808286848722604598[67] = 0.0;
   out_2808286848722604598[68] = 0.0;
   out_2808286848722604598[69] = 0.0;
   out_2808286848722604598[70] = 0.0;
   out_2808286848722604598[71] = 0.0;
   out_2808286848722604598[72] = 0.0;
   out_2808286848722604598[73] = 0.0;
   out_2808286848722604598[74] = 0.0;
   out_2808286848722604598[75] = 0.0;
   out_2808286848722604598[76] = 1.0;
   out_2808286848722604598[77] = 0.0;
   out_2808286848722604598[78] = 0.0;
   out_2808286848722604598[79] = 0.0;
   out_2808286848722604598[80] = 0.0;
   out_2808286848722604598[81] = 0.0;
   out_2808286848722604598[82] = 0.0;
   out_2808286848722604598[83] = 0.0;
   out_2808286848722604598[84] = 0.0;
   out_2808286848722604598[85] = 0.0;
   out_2808286848722604598[86] = 0.0;
   out_2808286848722604598[87] = 0.0;
   out_2808286848722604598[88] = 0.0;
   out_2808286848722604598[89] = 0.0;
   out_2808286848722604598[90] = 0.0;
   out_2808286848722604598[91] = 0.0;
   out_2808286848722604598[92] = 0.0;
   out_2808286848722604598[93] = 0.0;
   out_2808286848722604598[94] = 0.0;
   out_2808286848722604598[95] = 1.0;
   out_2808286848722604598[96] = 0.0;
   out_2808286848722604598[97] = 0.0;
   out_2808286848722604598[98] = 0.0;
   out_2808286848722604598[99] = 0.0;
   out_2808286848722604598[100] = 0.0;
   out_2808286848722604598[101] = 0.0;
   out_2808286848722604598[102] = 0.0;
   out_2808286848722604598[103] = 0.0;
   out_2808286848722604598[104] = 0.0;
   out_2808286848722604598[105] = 0.0;
   out_2808286848722604598[106] = 0.0;
   out_2808286848722604598[107] = 0.0;
   out_2808286848722604598[108] = 0.0;
   out_2808286848722604598[109] = 0.0;
   out_2808286848722604598[110] = 0.0;
   out_2808286848722604598[111] = 0.0;
   out_2808286848722604598[112] = 0.0;
   out_2808286848722604598[113] = 0.0;
   out_2808286848722604598[114] = 1.0;
   out_2808286848722604598[115] = 0.0;
   out_2808286848722604598[116] = 0.0;
   out_2808286848722604598[117] = 0.0;
   out_2808286848722604598[118] = 0.0;
   out_2808286848722604598[119] = 0.0;
   out_2808286848722604598[120] = 0.0;
   out_2808286848722604598[121] = 0.0;
   out_2808286848722604598[122] = 0.0;
   out_2808286848722604598[123] = 0.0;
   out_2808286848722604598[124] = 0.0;
   out_2808286848722604598[125] = 0.0;
   out_2808286848722604598[126] = 0.0;
   out_2808286848722604598[127] = 0.0;
   out_2808286848722604598[128] = 0.0;
   out_2808286848722604598[129] = 0.0;
   out_2808286848722604598[130] = 0.0;
   out_2808286848722604598[131] = 0.0;
   out_2808286848722604598[132] = 0.0;
   out_2808286848722604598[133] = 1.0;
   out_2808286848722604598[134] = 0.0;
   out_2808286848722604598[135] = 0.0;
   out_2808286848722604598[136] = 0.0;
   out_2808286848722604598[137] = 0.0;
   out_2808286848722604598[138] = 0.0;
   out_2808286848722604598[139] = 0.0;
   out_2808286848722604598[140] = 0.0;
   out_2808286848722604598[141] = 0.0;
   out_2808286848722604598[142] = 0.0;
   out_2808286848722604598[143] = 0.0;
   out_2808286848722604598[144] = 0.0;
   out_2808286848722604598[145] = 0.0;
   out_2808286848722604598[146] = 0.0;
   out_2808286848722604598[147] = 0.0;
   out_2808286848722604598[148] = 0.0;
   out_2808286848722604598[149] = 0.0;
   out_2808286848722604598[150] = 0.0;
   out_2808286848722604598[151] = 0.0;
   out_2808286848722604598[152] = 1.0;
   out_2808286848722604598[153] = 0.0;
   out_2808286848722604598[154] = 0.0;
   out_2808286848722604598[155] = 0.0;
   out_2808286848722604598[156] = 0.0;
   out_2808286848722604598[157] = 0.0;
   out_2808286848722604598[158] = 0.0;
   out_2808286848722604598[159] = 0.0;
   out_2808286848722604598[160] = 0.0;
   out_2808286848722604598[161] = 0.0;
   out_2808286848722604598[162] = 0.0;
   out_2808286848722604598[163] = 0.0;
   out_2808286848722604598[164] = 0.0;
   out_2808286848722604598[165] = 0.0;
   out_2808286848722604598[166] = 0.0;
   out_2808286848722604598[167] = 0.0;
   out_2808286848722604598[168] = 0.0;
   out_2808286848722604598[169] = 0.0;
   out_2808286848722604598[170] = 0.0;
   out_2808286848722604598[171] = 1.0;
   out_2808286848722604598[172] = 0.0;
   out_2808286848722604598[173] = 0.0;
   out_2808286848722604598[174] = 0.0;
   out_2808286848722604598[175] = 0.0;
   out_2808286848722604598[176] = 0.0;
   out_2808286848722604598[177] = 0.0;
   out_2808286848722604598[178] = 0.0;
   out_2808286848722604598[179] = 0.0;
   out_2808286848722604598[180] = 0.0;
   out_2808286848722604598[181] = 0.0;
   out_2808286848722604598[182] = 0.0;
   out_2808286848722604598[183] = 0.0;
   out_2808286848722604598[184] = 0.0;
   out_2808286848722604598[185] = 0.0;
   out_2808286848722604598[186] = 0.0;
   out_2808286848722604598[187] = 0.0;
   out_2808286848722604598[188] = 0.0;
   out_2808286848722604598[189] = 0.0;
   out_2808286848722604598[190] = 1.0;
   out_2808286848722604598[191] = 0.0;
   out_2808286848722604598[192] = 0.0;
   out_2808286848722604598[193] = 0.0;
   out_2808286848722604598[194] = 0.0;
   out_2808286848722604598[195] = 0.0;
   out_2808286848722604598[196] = 0.0;
   out_2808286848722604598[197] = 0.0;
   out_2808286848722604598[198] = 0.0;
   out_2808286848722604598[199] = 0.0;
   out_2808286848722604598[200] = 0.0;
   out_2808286848722604598[201] = 0.0;
   out_2808286848722604598[202] = 0.0;
   out_2808286848722604598[203] = 0.0;
   out_2808286848722604598[204] = 0.0;
   out_2808286848722604598[205] = 0.0;
   out_2808286848722604598[206] = 0.0;
   out_2808286848722604598[207] = 0.0;
   out_2808286848722604598[208] = 0.0;
   out_2808286848722604598[209] = 1.0;
   out_2808286848722604598[210] = 0.0;
   out_2808286848722604598[211] = 0.0;
   out_2808286848722604598[212] = 0.0;
   out_2808286848722604598[213] = 0.0;
   out_2808286848722604598[214] = 0.0;
   out_2808286848722604598[215] = 0.0;
   out_2808286848722604598[216] = 0.0;
   out_2808286848722604598[217] = 0.0;
   out_2808286848722604598[218] = 0.0;
   out_2808286848722604598[219] = 0.0;
   out_2808286848722604598[220] = 0.0;
   out_2808286848722604598[221] = 0.0;
   out_2808286848722604598[222] = 0.0;
   out_2808286848722604598[223] = 0.0;
   out_2808286848722604598[224] = 0.0;
   out_2808286848722604598[225] = 0.0;
   out_2808286848722604598[226] = 0.0;
   out_2808286848722604598[227] = 0.0;
   out_2808286848722604598[228] = 1.0;
   out_2808286848722604598[229] = 0.0;
   out_2808286848722604598[230] = 0.0;
   out_2808286848722604598[231] = 0.0;
   out_2808286848722604598[232] = 0.0;
   out_2808286848722604598[233] = 0.0;
   out_2808286848722604598[234] = 0.0;
   out_2808286848722604598[235] = 0.0;
   out_2808286848722604598[236] = 0.0;
   out_2808286848722604598[237] = 0.0;
   out_2808286848722604598[238] = 0.0;
   out_2808286848722604598[239] = 0.0;
   out_2808286848722604598[240] = 0.0;
   out_2808286848722604598[241] = 0.0;
   out_2808286848722604598[242] = 0.0;
   out_2808286848722604598[243] = 0.0;
   out_2808286848722604598[244] = 0.0;
   out_2808286848722604598[245] = 0.0;
   out_2808286848722604598[246] = 0.0;
   out_2808286848722604598[247] = 1.0;
   out_2808286848722604598[248] = 0.0;
   out_2808286848722604598[249] = 0.0;
   out_2808286848722604598[250] = 0.0;
   out_2808286848722604598[251] = 0.0;
   out_2808286848722604598[252] = 0.0;
   out_2808286848722604598[253] = 0.0;
   out_2808286848722604598[254] = 0.0;
   out_2808286848722604598[255] = 0.0;
   out_2808286848722604598[256] = 0.0;
   out_2808286848722604598[257] = 0.0;
   out_2808286848722604598[258] = 0.0;
   out_2808286848722604598[259] = 0.0;
   out_2808286848722604598[260] = 0.0;
   out_2808286848722604598[261] = 0.0;
   out_2808286848722604598[262] = 0.0;
   out_2808286848722604598[263] = 0.0;
   out_2808286848722604598[264] = 0.0;
   out_2808286848722604598[265] = 0.0;
   out_2808286848722604598[266] = 1.0;
   out_2808286848722604598[267] = 0.0;
   out_2808286848722604598[268] = 0.0;
   out_2808286848722604598[269] = 0.0;
   out_2808286848722604598[270] = 0.0;
   out_2808286848722604598[271] = 0.0;
   out_2808286848722604598[272] = 0.0;
   out_2808286848722604598[273] = 0.0;
   out_2808286848722604598[274] = 0.0;
   out_2808286848722604598[275] = 0.0;
   out_2808286848722604598[276] = 0.0;
   out_2808286848722604598[277] = 0.0;
   out_2808286848722604598[278] = 0.0;
   out_2808286848722604598[279] = 0.0;
   out_2808286848722604598[280] = 0.0;
   out_2808286848722604598[281] = 0.0;
   out_2808286848722604598[282] = 0.0;
   out_2808286848722604598[283] = 0.0;
   out_2808286848722604598[284] = 0.0;
   out_2808286848722604598[285] = 1.0;
   out_2808286848722604598[286] = 0.0;
   out_2808286848722604598[287] = 0.0;
   out_2808286848722604598[288] = 0.0;
   out_2808286848722604598[289] = 0.0;
   out_2808286848722604598[290] = 0.0;
   out_2808286848722604598[291] = 0.0;
   out_2808286848722604598[292] = 0.0;
   out_2808286848722604598[293] = 0.0;
   out_2808286848722604598[294] = 0.0;
   out_2808286848722604598[295] = 0.0;
   out_2808286848722604598[296] = 0.0;
   out_2808286848722604598[297] = 0.0;
   out_2808286848722604598[298] = 0.0;
   out_2808286848722604598[299] = 0.0;
   out_2808286848722604598[300] = 0.0;
   out_2808286848722604598[301] = 0.0;
   out_2808286848722604598[302] = 0.0;
   out_2808286848722604598[303] = 0.0;
   out_2808286848722604598[304] = 1.0;
   out_2808286848722604598[305] = 0.0;
   out_2808286848722604598[306] = 0.0;
   out_2808286848722604598[307] = 0.0;
   out_2808286848722604598[308] = 0.0;
   out_2808286848722604598[309] = 0.0;
   out_2808286848722604598[310] = 0.0;
   out_2808286848722604598[311] = 0.0;
   out_2808286848722604598[312] = 0.0;
   out_2808286848722604598[313] = 0.0;
   out_2808286848722604598[314] = 0.0;
   out_2808286848722604598[315] = 0.0;
   out_2808286848722604598[316] = 0.0;
   out_2808286848722604598[317] = 0.0;
   out_2808286848722604598[318] = 0.0;
   out_2808286848722604598[319] = 0.0;
   out_2808286848722604598[320] = 0.0;
   out_2808286848722604598[321] = 0.0;
   out_2808286848722604598[322] = 0.0;
   out_2808286848722604598[323] = 1.0;
}
void f_fun(double *state, double dt, double *out_8010051902915295729) {
   out_8010051902915295729[0] = atan2((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), -(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]));
   out_8010051902915295729[1] = asin(sin(dt*state[7])*cos(state[0])*cos(state[1]) - sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1]) + sin(state[1])*cos(dt*state[7])*cos(dt*state[8]));
   out_8010051902915295729[2] = atan2(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), -(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]));
   out_8010051902915295729[3] = dt*state[12] + state[3];
   out_8010051902915295729[4] = dt*state[13] + state[4];
   out_8010051902915295729[5] = dt*state[14] + state[5];
   out_8010051902915295729[6] = state[6];
   out_8010051902915295729[7] = state[7];
   out_8010051902915295729[8] = state[8];
   out_8010051902915295729[9] = state[9];
   out_8010051902915295729[10] = state[10];
   out_8010051902915295729[11] = state[11];
   out_8010051902915295729[12] = state[12];
   out_8010051902915295729[13] = state[13];
   out_8010051902915295729[14] = state[14];
   out_8010051902915295729[15] = state[15];
   out_8010051902915295729[16] = state[16];
   out_8010051902915295729[17] = state[17];
}
void F_fun(double *state, double dt, double *out_2306350305060553715) {
   out_2306350305060553715[0] = ((-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*cos(state[0])*cos(state[1]) - sin(state[0])*cos(dt*state[6])*cos(dt*state[7])*cos(state[1]))*(-(sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) - sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2)) + ((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*cos(state[0])*cos(state[1]) - sin(dt*state[6])*sin(state[0])*cos(dt*state[7])*cos(state[1]))*(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2));
   out_2306350305060553715[1] = ((-sin(dt*state[6])*sin(dt*state[8]) - sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*cos(state[1]) - (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*sin(state[1]) - sin(state[1])*cos(dt*state[6])*cos(dt*state[7])*cos(state[0]))*(-(sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) - sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2)) + (-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))*(-(sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*sin(state[1]) + (-sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) + sin(dt*state[8])*cos(dt*state[6]))*cos(state[1]) - sin(dt*state[6])*sin(state[1])*cos(dt*state[7])*cos(state[0]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2));
   out_2306350305060553715[2] = 0;
   out_2306350305060553715[3] = 0;
   out_2306350305060553715[4] = 0;
   out_2306350305060553715[5] = 0;
   out_2306350305060553715[6] = (-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))*(dt*cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]) + (-dt*sin(dt*state[6])*sin(dt*state[8]) - dt*sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-dt*sin(dt*state[6])*cos(dt*state[8]) + dt*sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2)) + (-(sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) - sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))*(-dt*sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]) + (-dt*sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) - dt*cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (dt*sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - dt*sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2));
   out_2306350305060553715[7] = (-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))*(-dt*sin(dt*state[6])*sin(dt*state[7])*cos(state[0])*cos(state[1]) + dt*sin(dt*state[6])*sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1]) - dt*sin(dt*state[6])*sin(state[1])*cos(dt*state[7])*cos(dt*state[8]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2)) + (-(sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) - sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))*(-dt*sin(dt*state[7])*cos(dt*state[6])*cos(state[0])*cos(state[1]) + dt*sin(dt*state[8])*sin(state[0])*cos(dt*state[6])*cos(dt*state[7])*cos(state[1]) - dt*sin(state[1])*cos(dt*state[6])*cos(dt*state[7])*cos(dt*state[8]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2));
   out_2306350305060553715[8] = ((dt*sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + dt*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (dt*sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - dt*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]))*(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2)) + ((dt*sin(dt*state[6])*sin(dt*state[8]) + dt*sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (-dt*sin(dt*state[6])*cos(dt*state[8]) + dt*sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]))*(-(sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) + (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) - sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]))/(pow(-(sin(dt*state[6])*sin(dt*state[8]) + sin(dt*state[7])*cos(dt*state[6])*cos(dt*state[8]))*sin(state[1]) + (-sin(dt*state[6])*cos(dt*state[8]) + sin(dt*state[7])*sin(dt*state[8])*cos(dt*state[6]))*sin(state[0])*cos(state[1]) + cos(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2) + pow((sin(dt*state[6])*sin(dt*state[7])*sin(dt*state[8]) + cos(dt*state[6])*cos(dt*state[8]))*sin(state[0])*cos(state[1]) - (sin(dt*state[6])*sin(dt*state[7])*cos(dt*state[8]) - sin(dt*state[8])*cos(dt*state[6]))*sin(state[1]) + sin(dt*state[6])*cos(dt*state[7])*cos(state[0])*cos(state[1]), 2));
   out_2306350305060553715[9] = 0;
   out_2306350305060553715[10] = 0;
   out_2306350305060553715[11] = 0;
   out_2306350305060553715[12] = 0;
   out_2306350305060553715[13] = 0;
   out_2306350305060553715[14] = 0;
   out_2306350305060553715[15] = 0;
   out_2306350305060553715[16] = 0;
   out_2306350305060553715[17] = 0;
   out_2306350305060553715[18] = (-sin(dt*state[7])*sin(state[0])*cos(state[1]) - sin(dt*state[8])*cos(dt*state[7])*cos(state[0])*cos(state[1]))/sqrt(1 - pow(sin(dt*state[7])*cos(state[0])*cos(state[1]) - sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1]) + sin(state[1])*cos(dt*state[7])*cos(dt*state[8]), 2));
   out_2306350305060553715[19] = (-sin(dt*state[7])*sin(state[1])*cos(state[0]) + sin(dt*state[8])*sin(state[0])*sin(state[1])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))/sqrt(1 - pow(sin(dt*state[7])*cos(state[0])*cos(state[1]) - sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1]) + sin(state[1])*cos(dt*state[7])*cos(dt*state[8]), 2));
   out_2306350305060553715[20] = 0;
   out_2306350305060553715[21] = 0;
   out_2306350305060553715[22] = 0;
   out_2306350305060553715[23] = 0;
   out_2306350305060553715[24] = 0;
   out_2306350305060553715[25] = (dt*sin(dt*state[7])*sin(dt*state[8])*sin(state[0])*cos(state[1]) - dt*sin(dt*state[7])*sin(state[1])*cos(dt*state[8]) + dt*cos(dt*state[7])*cos(state[0])*cos(state[1]))/sqrt(1 - pow(sin(dt*state[7])*cos(state[0])*cos(state[1]) - sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1]) + sin(state[1])*cos(dt*state[7])*cos(dt*state[8]), 2));
   out_2306350305060553715[26] = (-dt*sin(dt*state[8])*sin(state[1])*cos(dt*state[7]) - dt*sin(state[0])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))/sqrt(1 - pow(sin(dt*state[7])*cos(state[0])*cos(state[1]) - sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1]) + sin(state[1])*cos(dt*state[7])*cos(dt*state[8]), 2));
   out_2306350305060553715[27] = 0;
   out_2306350305060553715[28] = 0;
   out_2306350305060553715[29] = 0;
   out_2306350305060553715[30] = 0;
   out_2306350305060553715[31] = 0;
   out_2306350305060553715[32] = 0;
   out_2306350305060553715[33] = 0;
   out_2306350305060553715[34] = 0;
   out_2306350305060553715[35] = 0;
   out_2306350305060553715[36] = ((sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[7]))*((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) - (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) - sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2)) + ((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[7]))*(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2));
   out_2306350305060553715[37] = (-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))*(-sin(dt*state[7])*sin(state[2])*cos(state[0])*cos(state[1]) + sin(dt*state[8])*sin(state[0])*sin(state[2])*cos(dt*state[7])*cos(state[1]) - sin(state[1])*sin(state[2])*cos(dt*state[7])*cos(dt*state[8]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2)) + ((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) - (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) - sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))*(-sin(dt*state[7])*cos(state[0])*cos(state[1])*cos(state[2]) + sin(dt*state[8])*sin(state[0])*cos(dt*state[7])*cos(state[1])*cos(state[2]) - sin(state[1])*cos(dt*state[7])*cos(dt*state[8])*cos(state[2]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2));
   out_2306350305060553715[38] = ((-sin(state[0])*sin(state[2]) - sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))*(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2)) + ((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (-sin(state[0])*sin(state[1])*sin(state[2]) - cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) - sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))*((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) - (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) - sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2));
   out_2306350305060553715[39] = 0;
   out_2306350305060553715[40] = 0;
   out_2306350305060553715[41] = 0;
   out_2306350305060553715[42] = 0;
   out_2306350305060553715[43] = (-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))*(dt*(sin(state[0])*cos(state[2]) - sin(state[1])*sin(state[2])*cos(state[0]))*cos(dt*state[7]) - dt*(sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[7])*sin(dt*state[8]) - dt*sin(dt*state[7])*sin(state[2])*cos(dt*state[8])*cos(state[1]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2)) + ((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) - (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) - sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))*(dt*(-sin(state[0])*sin(state[2]) - sin(state[1])*cos(state[0])*cos(state[2]))*cos(dt*state[7]) - dt*(sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[7])*sin(dt*state[8]) - dt*sin(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2));
   out_2306350305060553715[44] = (dt*(sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*cos(dt*state[7])*cos(dt*state[8]) - dt*sin(dt*state[8])*sin(state[2])*cos(dt*state[7])*cos(state[1]))*(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2)) + (dt*(sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*cos(dt*state[7])*cos(dt*state[8]) - dt*sin(dt*state[8])*cos(dt*state[7])*cos(state[1])*cos(state[2]))*((-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) - (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) - sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]))/(pow(-(sin(state[0])*sin(state[2]) + sin(state[1])*cos(state[0])*cos(state[2]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*cos(state[2]) - sin(state[2])*cos(state[0]))*sin(dt*state[8])*cos(dt*state[7]) + cos(dt*state[7])*cos(dt*state[8])*cos(state[1])*cos(state[2]), 2) + pow(-(-sin(state[0])*cos(state[2]) + sin(state[1])*sin(state[2])*cos(state[0]))*sin(dt*state[7]) + (sin(state[0])*sin(state[1])*sin(state[2]) + cos(state[0])*cos(state[2]))*sin(dt*state[8])*cos(dt*state[7]) + sin(state[2])*cos(dt*state[7])*cos(dt*state[8])*cos(state[1]), 2));
   out_2306350305060553715[45] = 0;
   out_2306350305060553715[46] = 0;
   out_2306350305060553715[47] = 0;
   out_2306350305060553715[48] = 0;
   out_2306350305060553715[49] = 0;
   out_2306350305060553715[50] = 0;
   out_2306350305060553715[51] = 0;
   out_2306350305060553715[52] = 0;
   out_2306350305060553715[53] = 0;
   out_2306350305060553715[54] = 0;
   out_2306350305060553715[55] = 0;
   out_2306350305060553715[56] = 0;
   out_2306350305060553715[57] = 1;
   out_2306350305060553715[58] = 0;
   out_2306350305060553715[59] = 0;
   out_2306350305060553715[60] = 0;
   out_2306350305060553715[61] = 0;
   out_2306350305060553715[62] = 0;
   out_2306350305060553715[63] = 0;
   out_2306350305060553715[64] = 0;
   out_2306350305060553715[65] = 0;
   out_2306350305060553715[66] = dt;
   out_2306350305060553715[67] = 0;
   out_2306350305060553715[68] = 0;
   out_2306350305060553715[69] = 0;
   out_2306350305060553715[70] = 0;
   out_2306350305060553715[71] = 0;
   out_2306350305060553715[72] = 0;
   out_2306350305060553715[73] = 0;
   out_2306350305060553715[74] = 0;
   out_2306350305060553715[75] = 0;
   out_2306350305060553715[76] = 1;
   out_2306350305060553715[77] = 0;
   out_2306350305060553715[78] = 0;
   out_2306350305060553715[79] = 0;
   out_2306350305060553715[80] = 0;
   out_2306350305060553715[81] = 0;
   out_2306350305060553715[82] = 0;
   out_2306350305060553715[83] = 0;
   out_2306350305060553715[84] = 0;
   out_2306350305060553715[85] = dt;
   out_2306350305060553715[86] = 0;
   out_2306350305060553715[87] = 0;
   out_2306350305060553715[88] = 0;
   out_2306350305060553715[89] = 0;
   out_2306350305060553715[90] = 0;
   out_2306350305060553715[91] = 0;
   out_2306350305060553715[92] = 0;
   out_2306350305060553715[93] = 0;
   out_2306350305060553715[94] = 0;
   out_2306350305060553715[95] = 1;
   out_2306350305060553715[96] = 0;
   out_2306350305060553715[97] = 0;
   out_2306350305060553715[98] = 0;
   out_2306350305060553715[99] = 0;
   out_2306350305060553715[100] = 0;
   out_2306350305060553715[101] = 0;
   out_2306350305060553715[102] = 0;
   out_2306350305060553715[103] = 0;
   out_2306350305060553715[104] = dt;
   out_2306350305060553715[105] = 0;
   out_2306350305060553715[106] = 0;
   out_2306350305060553715[107] = 0;
   out_2306350305060553715[108] = 0;
   out_2306350305060553715[109] = 0;
   out_2306350305060553715[110] = 0;
   out_2306350305060553715[111] = 0;
   out_2306350305060553715[112] = 0;
   out_2306350305060553715[113] = 0;
   out_2306350305060553715[114] = 1;
   out_2306350305060553715[115] = 0;
   out_2306350305060553715[116] = 0;
   out_2306350305060553715[117] = 0;
   out_2306350305060553715[118] = 0;
   out_2306350305060553715[119] = 0;
   out_2306350305060553715[120] = 0;
   out_2306350305060553715[121] = 0;
   out_2306350305060553715[122] = 0;
   out_2306350305060553715[123] = 0;
   out_2306350305060553715[124] = 0;
   out_2306350305060553715[125] = 0;
   out_2306350305060553715[126] = 0;
   out_2306350305060553715[127] = 0;
   out_2306350305060553715[128] = 0;
   out_2306350305060553715[129] = 0;
   out_2306350305060553715[130] = 0;
   out_2306350305060553715[131] = 0;
   out_2306350305060553715[132] = 0;
   out_2306350305060553715[133] = 1;
   out_2306350305060553715[134] = 0;
   out_2306350305060553715[135] = 0;
   out_2306350305060553715[136] = 0;
   out_2306350305060553715[137] = 0;
   out_2306350305060553715[138] = 0;
   out_2306350305060553715[139] = 0;
   out_2306350305060553715[140] = 0;
   out_2306350305060553715[141] = 0;
   out_2306350305060553715[142] = 0;
   out_2306350305060553715[143] = 0;
   out_2306350305060553715[144] = 0;
   out_2306350305060553715[145] = 0;
   out_2306350305060553715[146] = 0;
   out_2306350305060553715[147] = 0;
   out_2306350305060553715[148] = 0;
   out_2306350305060553715[149] = 0;
   out_2306350305060553715[150] = 0;
   out_2306350305060553715[151] = 0;
   out_2306350305060553715[152] = 1;
   out_2306350305060553715[153] = 0;
   out_2306350305060553715[154] = 0;
   out_2306350305060553715[155] = 0;
   out_2306350305060553715[156] = 0;
   out_2306350305060553715[157] = 0;
   out_2306350305060553715[158] = 0;
   out_2306350305060553715[159] = 0;
   out_2306350305060553715[160] = 0;
   out_2306350305060553715[161] = 0;
   out_2306350305060553715[162] = 0;
   out_2306350305060553715[163] = 0;
   out_2306350305060553715[164] = 0;
   out_2306350305060553715[165] = 0;
   out_2306350305060553715[166] = 0;
   out_2306350305060553715[167] = 0;
   out_2306350305060553715[168] = 0;
   out_2306350305060553715[169] = 0;
   out_2306350305060553715[170] = 0;
   out_2306350305060553715[171] = 1;
   out_2306350305060553715[172] = 0;
   out_2306350305060553715[173] = 0;
   out_2306350305060553715[174] = 0;
   out_2306350305060553715[175] = 0;
   out_2306350305060553715[176] = 0;
   out_2306350305060553715[177] = 0;
   out_2306350305060553715[178] = 0;
   out_2306350305060553715[179] = 0;
   out_2306350305060553715[180] = 0;
   out_2306350305060553715[181] = 0;
   out_2306350305060553715[182] = 0;
   out_2306350305060553715[183] = 0;
   out_2306350305060553715[184] = 0;
   out_2306350305060553715[185] = 0;
   out_2306350305060553715[186] = 0;
   out_2306350305060553715[187] = 0;
   out_2306350305060553715[188] = 0;
   out_2306350305060553715[189] = 0;
   out_2306350305060553715[190] = 1;
   out_2306350305060553715[191] = 0;
   out_2306350305060553715[192] = 0;
   out_2306350305060553715[193] = 0;
   out_2306350305060553715[194] = 0;
   out_2306350305060553715[195] = 0;
   out_2306350305060553715[196] = 0;
   out_2306350305060553715[197] = 0;
   out_2306350305060553715[198] = 0;
   out_2306350305060553715[199] = 0;
   out_2306350305060553715[200] = 0;
   out_2306350305060553715[201] = 0;
   out_2306350305060553715[202] = 0;
   out_2306350305060553715[203] = 0;
   out_2306350305060553715[204] = 0;
   out_2306350305060553715[205] = 0;
   out_2306350305060553715[206] = 0;
   out_2306350305060553715[207] = 0;
   out_2306350305060553715[208] = 0;
   out_2306350305060553715[209] = 1;
   out_2306350305060553715[210] = 0;
   out_2306350305060553715[211] = 0;
   out_2306350305060553715[212] = 0;
   out_2306350305060553715[213] = 0;
   out_2306350305060553715[214] = 0;
   out_2306350305060553715[215] = 0;
   out_2306350305060553715[216] = 0;
   out_2306350305060553715[217] = 0;
   out_2306350305060553715[218] = 0;
   out_2306350305060553715[219] = 0;
   out_2306350305060553715[220] = 0;
   out_2306350305060553715[221] = 0;
   out_2306350305060553715[222] = 0;
   out_2306350305060553715[223] = 0;
   out_2306350305060553715[224] = 0;
   out_2306350305060553715[225] = 0;
   out_2306350305060553715[226] = 0;
   out_2306350305060553715[227] = 0;
   out_2306350305060553715[228] = 1;
   out_2306350305060553715[229] = 0;
   out_2306350305060553715[230] = 0;
   out_2306350305060553715[231] = 0;
   out_2306350305060553715[232] = 0;
   out_2306350305060553715[233] = 0;
   out_2306350305060553715[234] = 0;
   out_2306350305060553715[235] = 0;
   out_2306350305060553715[236] = 0;
   out_2306350305060553715[237] = 0;
   out_2306350305060553715[238] = 0;
   out_2306350305060553715[239] = 0;
   out_2306350305060553715[240] = 0;
   out_2306350305060553715[241] = 0;
   out_2306350305060553715[242] = 0;
   out_2306350305060553715[243] = 0;
   out_2306350305060553715[244] = 0;
   out_2306350305060553715[245] = 0;
   out_2306350305060553715[246] = 0;
   out_2306350305060553715[247] = 1;
   out_2306350305060553715[248] = 0;
   out_2306350305060553715[249] = 0;
   out_2306350305060553715[250] = 0;
   out_2306350305060553715[251] = 0;
   out_2306350305060553715[252] = 0;
   out_2306350305060553715[253] = 0;
   out_2306350305060553715[254] = 0;
   out_2306350305060553715[255] = 0;
   out_2306350305060553715[256] = 0;
   out_2306350305060553715[257] = 0;
   out_2306350305060553715[258] = 0;
   out_2306350305060553715[259] = 0;
   out_2306350305060553715[260] = 0;
   out_2306350305060553715[261] = 0;
   out_2306350305060553715[262] = 0;
   out_2306350305060553715[263] = 0;
   out_2306350305060553715[264] = 0;
   out_2306350305060553715[265] = 0;
   out_2306350305060553715[266] = 1;
   out_2306350305060553715[267] = 0;
   out_2306350305060553715[268] = 0;
   out_2306350305060553715[269] = 0;
   out_2306350305060553715[270] = 0;
   out_2306350305060553715[271] = 0;
   out_2306350305060553715[272] = 0;
   out_2306350305060553715[273] = 0;
   out_2306350305060553715[274] = 0;
   out_2306350305060553715[275] = 0;
   out_2306350305060553715[276] = 0;
   out_2306350305060553715[277] = 0;
   out_2306350305060553715[278] = 0;
   out_2306350305060553715[279] = 0;
   out_2306350305060553715[280] = 0;
   out_2306350305060553715[281] = 0;
   out_2306350305060553715[282] = 0;
   out_2306350305060553715[283] = 0;
   out_2306350305060553715[284] = 0;
   out_2306350305060553715[285] = 1;
   out_2306350305060553715[286] = 0;
   out_2306350305060553715[287] = 0;
   out_2306350305060553715[288] = 0;
   out_2306350305060553715[289] = 0;
   out_2306350305060553715[290] = 0;
   out_2306350305060553715[291] = 0;
   out_2306350305060553715[292] = 0;
   out_2306350305060553715[293] = 0;
   out_2306350305060553715[294] = 0;
   out_2306350305060553715[295] = 0;
   out_2306350305060553715[296] = 0;
   out_2306350305060553715[297] = 0;
   out_2306350305060553715[298] = 0;
   out_2306350305060553715[299] = 0;
   out_2306350305060553715[300] = 0;
   out_2306350305060553715[301] = 0;
   out_2306350305060553715[302] = 0;
   out_2306350305060553715[303] = 0;
   out_2306350305060553715[304] = 1;
   out_2306350305060553715[305] = 0;
   out_2306350305060553715[306] = 0;
   out_2306350305060553715[307] = 0;
   out_2306350305060553715[308] = 0;
   out_2306350305060553715[309] = 0;
   out_2306350305060553715[310] = 0;
   out_2306350305060553715[311] = 0;
   out_2306350305060553715[312] = 0;
   out_2306350305060553715[313] = 0;
   out_2306350305060553715[314] = 0;
   out_2306350305060553715[315] = 0;
   out_2306350305060553715[316] = 0;
   out_2306350305060553715[317] = 0;
   out_2306350305060553715[318] = 0;
   out_2306350305060553715[319] = 0;
   out_2306350305060553715[320] = 0;
   out_2306350305060553715[321] = 0;
   out_2306350305060553715[322] = 0;
   out_2306350305060553715[323] = 1;
}
void h_4(double *state, double *unused, double *out_2488208129160516195) {
   out_2488208129160516195[0] = state[6] + state[9];
   out_2488208129160516195[1] = state[7] + state[10];
   out_2488208129160516195[2] = state[8] + state[11];
}
void H_4(double *state, double *unused, double *out_6694095558929125676) {
   out_6694095558929125676[0] = 0;
   out_6694095558929125676[1] = 0;
   out_6694095558929125676[2] = 0;
   out_6694095558929125676[3] = 0;
   out_6694095558929125676[4] = 0;
   out_6694095558929125676[5] = 0;
   out_6694095558929125676[6] = 1;
   out_6694095558929125676[7] = 0;
   out_6694095558929125676[8] = 0;
   out_6694095558929125676[9] = 1;
   out_6694095558929125676[10] = 0;
   out_6694095558929125676[11] = 0;
   out_6694095558929125676[12] = 0;
   out_6694095558929125676[13] = 0;
   out_6694095558929125676[14] = 0;
   out_6694095558929125676[15] = 0;
   out_6694095558929125676[16] = 0;
   out_6694095558929125676[17] = 0;
   out_6694095558929125676[18] = 0;
   out_6694095558929125676[19] = 0;
   out_6694095558929125676[20] = 0;
   out_6694095558929125676[21] = 0;
   out_6694095558929125676[22] = 0;
   out_6694095558929125676[23] = 0;
   out_6694095558929125676[24] = 0;
   out_6694095558929125676[25] = 1;
   out_6694095558929125676[26] = 0;
   out_6694095558929125676[27] = 0;
   out_6694095558929125676[28] = 1;
   out_6694095558929125676[29] = 0;
   out_6694095558929125676[30] = 0;
   out_6694095558929125676[31] = 0;
   out_6694095558929125676[32] = 0;
   out_6694095558929125676[33] = 0;
   out_6694095558929125676[34] = 0;
   out_6694095558929125676[35] = 0;
   out_6694095558929125676[36] = 0;
   out_6694095558929125676[37] = 0;
   out_6694095558929125676[38] = 0;
   out_6694095558929125676[39] = 0;
   out_6694095558929125676[40] = 0;
   out_6694095558929125676[41] = 0;
   out_6694095558929125676[42] = 0;
   out_6694095558929125676[43] = 0;
   out_6694095558929125676[44] = 1;
   out_6694095558929125676[45] = 0;
   out_6694095558929125676[46] = 0;
   out_6694095558929125676[47] = 1;
   out_6694095558929125676[48] = 0;
   out_6694095558929125676[49] = 0;
   out_6694095558929125676[50] = 0;
   out_6694095558929125676[51] = 0;
   out_6694095558929125676[52] = 0;
   out_6694095558929125676[53] = 0;
}
void h_10(double *state, double *unused, double *out_5156718307535263851) {
   out_5156718307535263851[0] = 9.8100000000000005*sin(state[1]) - state[4]*state[8] + state[5]*state[7] + state[12] + state[15];
   out_5156718307535263851[1] = -9.8100000000000005*sin(state[0])*cos(state[1]) + state[3]*state[8] - state[5]*state[6] + state[13] + state[16];
   out_5156718307535263851[2] = -9.8100000000000005*cos(state[0])*cos(state[1]) - state[3]*state[7] + state[4]*state[6] + state[14] + state[17];
}
void H_10(double *state, double *unused, double *out_3838175562507008774) {
   out_3838175562507008774[0] = 0;
   out_3838175562507008774[1] = 9.8100000000000005*cos(state[1]);
   out_3838175562507008774[2] = 0;
   out_3838175562507008774[3] = 0;
   out_3838175562507008774[4] = -state[8];
   out_3838175562507008774[5] = state[7];
   out_3838175562507008774[6] = 0;
   out_3838175562507008774[7] = state[5];
   out_3838175562507008774[8] = -state[4];
   out_3838175562507008774[9] = 0;
   out_3838175562507008774[10] = 0;
   out_3838175562507008774[11] = 0;
   out_3838175562507008774[12] = 1;
   out_3838175562507008774[13] = 0;
   out_3838175562507008774[14] = 0;
   out_3838175562507008774[15] = 1;
   out_3838175562507008774[16] = 0;
   out_3838175562507008774[17] = 0;
   out_3838175562507008774[18] = -9.8100000000000005*cos(state[0])*cos(state[1]);
   out_3838175562507008774[19] = 9.8100000000000005*sin(state[0])*sin(state[1]);
   out_3838175562507008774[20] = 0;
   out_3838175562507008774[21] = state[8];
   out_3838175562507008774[22] = 0;
   out_3838175562507008774[23] = -state[6];
   out_3838175562507008774[24] = -state[5];
   out_3838175562507008774[25] = 0;
   out_3838175562507008774[26] = state[3];
   out_3838175562507008774[27] = 0;
   out_3838175562507008774[28] = 0;
   out_3838175562507008774[29] = 0;
   out_3838175562507008774[30] = 0;
   out_3838175562507008774[31] = 1;
   out_3838175562507008774[32] = 0;
   out_3838175562507008774[33] = 0;
   out_3838175562507008774[34] = 1;
   out_3838175562507008774[35] = 0;
   out_3838175562507008774[36] = 9.8100000000000005*sin(state[0])*cos(state[1]);
   out_3838175562507008774[37] = 9.8100000000000005*sin(state[1])*cos(state[0]);
   out_3838175562507008774[38] = 0;
   out_3838175562507008774[39] = -state[7];
   out_3838175562507008774[40] = state[6];
   out_3838175562507008774[41] = 0;
   out_3838175562507008774[42] = state[4];
   out_3838175562507008774[43] = -state[3];
   out_3838175562507008774[44] = 0;
   out_3838175562507008774[45] = 0;
   out_3838175562507008774[46] = 0;
   out_3838175562507008774[47] = 0;
   out_3838175562507008774[48] = 0;
   out_3838175562507008774[49] = 0;
   out_3838175562507008774[50] = 1;
   out_3838175562507008774[51] = 0;
   out_3838175562507008774[52] = 0;
   out_3838175562507008774[53] = 1;
}
void h_13(double *state, double *unused, double *out_1465623408622798120) {
   out_1465623408622798120[0] = state[3];
   out_1465623408622798120[1] = state[4];
   out_1465623408622798120[2] = state[5];
}
void H_13(double *state, double *unused, double *out_8540374689448093139) {
   out_8540374689448093139[0] = 0;
   out_8540374689448093139[1] = 0;
   out_8540374689448093139[2] = 0;
   out_8540374689448093139[3] = 1;
   out_8540374689448093139[4] = 0;
   out_8540374689448093139[5] = 0;
   out_8540374689448093139[6] = 0;
   out_8540374689448093139[7] = 0;
   out_8540374689448093139[8] = 0;
   out_8540374689448093139[9] = 0;
   out_8540374689448093139[10] = 0;
   out_8540374689448093139[11] = 0;
   out_8540374689448093139[12] = 0;
   out_8540374689448093139[13] = 0;
   out_8540374689448093139[14] = 0;
   out_8540374689448093139[15] = 0;
   out_8540374689448093139[16] = 0;
   out_8540374689448093139[17] = 0;
   out_8540374689448093139[18] = 0;
   out_8540374689448093139[19] = 0;
   out_8540374689448093139[20] = 0;
   out_8540374689448093139[21] = 0;
   out_8540374689448093139[22] = 1;
   out_8540374689448093139[23] = 0;
   out_8540374689448093139[24] = 0;
   out_8540374689448093139[25] = 0;
   out_8540374689448093139[26] = 0;
   out_8540374689448093139[27] = 0;
   out_8540374689448093139[28] = 0;
   out_8540374689448093139[29] = 0;
   out_8540374689448093139[30] = 0;
   out_8540374689448093139[31] = 0;
   out_8540374689448093139[32] = 0;
   out_8540374689448093139[33] = 0;
   out_8540374689448093139[34] = 0;
   out_8540374689448093139[35] = 0;
   out_8540374689448093139[36] = 0;
   out_8540374689448093139[37] = 0;
   out_8540374689448093139[38] = 0;
   out_8540374689448093139[39] = 0;
   out_8540374689448093139[40] = 0;
   out_8540374689448093139[41] = 1;
   out_8540374689448093139[42] = 0;
   out_8540374689448093139[43] = 0;
   out_8540374689448093139[44] = 0;
   out_8540374689448093139[45] = 0;
   out_8540374689448093139[46] = 0;
   out_8540374689448093139[47] = 0;
   out_8540374689448093139[48] = 0;
   out_8540374689448093139[49] = 0;
   out_8540374689448093139[50] = 0;
   out_8540374689448093139[51] = 0;
   out_8540374689448093139[52] = 0;
   out_8540374689448093139[53] = 0;
}
void h_14(double *state, double *unused, double *out_1047376635733848341) {
   out_1047376635733848341[0] = state[6];
   out_1047376635733848341[1] = state[7];
   out_1047376635733848341[2] = state[8];
}
void H_14(double *state, double *unused, double *out_7789407658440941411) {
   out_7789407658440941411[0] = 0;
   out_7789407658440941411[1] = 0;
   out_7789407658440941411[2] = 0;
   out_7789407658440941411[3] = 0;
   out_7789407658440941411[4] = 0;
   out_7789407658440941411[5] = 0;
   out_7789407658440941411[6] = 1;
   out_7789407658440941411[7] = 0;
   out_7789407658440941411[8] = 0;
   out_7789407658440941411[9] = 0;
   out_7789407658440941411[10] = 0;
   out_7789407658440941411[11] = 0;
   out_7789407658440941411[12] = 0;
   out_7789407658440941411[13] = 0;
   out_7789407658440941411[14] = 0;
   out_7789407658440941411[15] = 0;
   out_7789407658440941411[16] = 0;
   out_7789407658440941411[17] = 0;
   out_7789407658440941411[18] = 0;
   out_7789407658440941411[19] = 0;
   out_7789407658440941411[20] = 0;
   out_7789407658440941411[21] = 0;
   out_7789407658440941411[22] = 0;
   out_7789407658440941411[23] = 0;
   out_7789407658440941411[24] = 0;
   out_7789407658440941411[25] = 1;
   out_7789407658440941411[26] = 0;
   out_7789407658440941411[27] = 0;
   out_7789407658440941411[28] = 0;
   out_7789407658440941411[29] = 0;
   out_7789407658440941411[30] = 0;
   out_7789407658440941411[31] = 0;
   out_7789407658440941411[32] = 0;
   out_7789407658440941411[33] = 0;
   out_7789407658440941411[34] = 0;
   out_7789407658440941411[35] = 0;
   out_7789407658440941411[36] = 0;
   out_7789407658440941411[37] = 0;
   out_7789407658440941411[38] = 0;
   out_7789407658440941411[39] = 0;
   out_7789407658440941411[40] = 0;
   out_7789407658440941411[41] = 0;
   out_7789407658440941411[42] = 0;
   out_7789407658440941411[43] = 0;
   out_7789407658440941411[44] = 1;
   out_7789407658440941411[45] = 0;
   out_7789407658440941411[46] = 0;
   out_7789407658440941411[47] = 0;
   out_7789407658440941411[48] = 0;
   out_7789407658440941411[49] = 0;
   out_7789407658440941411[50] = 0;
   out_7789407658440941411[51] = 0;
   out_7789407658440941411[52] = 0;
   out_7789407658440941411[53] = 0;
}
#include <eigen3/Eigen/Dense>
#include <iostream>

typedef Eigen::Matrix<double, DIM, DIM, Eigen::RowMajor> DDM;
typedef Eigen::Matrix<double, EDIM, EDIM, Eigen::RowMajor> EEM;
typedef Eigen::Matrix<double, DIM, EDIM, Eigen::RowMajor> DEM;

void predict(double *in_x, double *in_P, double *in_Q, double dt) {
  typedef Eigen::Matrix<double, MEDIM, MEDIM, Eigen::RowMajor> RRM;

  double nx[DIM] = {0};
  double in_F[EDIM*EDIM] = {0};

  // functions from sympy
  f_fun(in_x, dt, nx);
  F_fun(in_x, dt, in_F);


  EEM F(in_F);
  EEM P(in_P);
  EEM Q(in_Q);

  RRM F_main = F.topLeftCorner(MEDIM, MEDIM);
  P.topLeftCorner(MEDIM, MEDIM) = (F_main * P.topLeftCorner(MEDIM, MEDIM)) * F_main.transpose();
  P.topRightCorner(MEDIM, EDIM - MEDIM) = F_main * P.topRightCorner(MEDIM, EDIM - MEDIM);
  P.bottomLeftCorner(EDIM - MEDIM, MEDIM) = P.bottomLeftCorner(EDIM - MEDIM, MEDIM) * F_main.transpose();

  P = P + dt*Q;

  // copy out state
  memcpy(in_x, nx, DIM * sizeof(double));
  memcpy(in_P, P.data(), EDIM * EDIM * sizeof(double));
}

// note: extra_args dim only correct when null space projecting
// otherwise 1
template <int ZDIM, int EADIM, bool MAHA_TEST>
void update(double *in_x, double *in_P, Hfun h_fun, Hfun H_fun, Hfun Hea_fun, double *in_z, double *in_R, double *in_ea, double MAHA_THRESHOLD) {
  typedef Eigen::Matrix<double, ZDIM, ZDIM, Eigen::RowMajor> ZZM;
  typedef Eigen::Matrix<double, ZDIM, DIM, Eigen::RowMajor> ZDM;
  typedef Eigen::Matrix<double, Eigen::Dynamic, EDIM, Eigen::RowMajor> XEM;
  //typedef Eigen::Matrix<double, EDIM, ZDIM, Eigen::RowMajor> EZM;
  typedef Eigen::Matrix<double, Eigen::Dynamic, 1> X1M;
  typedef Eigen::Matrix<double, Eigen::Dynamic, Eigen::Dynamic, Eigen::RowMajor> XXM;

  double in_hx[ZDIM] = {0};
  double in_H[ZDIM * DIM] = {0};
  double in_H_mod[EDIM * DIM] = {0};
  double delta_x[EDIM] = {0};
  double x_new[DIM] = {0};


  // state x, P
  Eigen::Matrix<double, ZDIM, 1> z(in_z);
  EEM P(in_P);
  ZZM pre_R(in_R);

  // functions from sympy
  h_fun(in_x, in_ea, in_hx);
  H_fun(in_x, in_ea, in_H);
  ZDM pre_H(in_H);

  // get y (y = z - hx)
  Eigen::Matrix<double, ZDIM, 1> pre_y(in_hx); pre_y = z - pre_y;
  X1M y; XXM H; XXM R;
  if (Hea_fun){
    typedef Eigen::Matrix<double, ZDIM, EADIM, Eigen::RowMajor> ZAM;
    double in_Hea[ZDIM * EADIM] = {0};
    Hea_fun(in_x, in_ea, in_Hea);
    ZAM Hea(in_Hea);
    XXM A = Hea.transpose().fullPivLu().kernel();


    y = A.transpose() * pre_y;
    H = A.transpose() * pre_H;
    R = A.transpose() * pre_R * A;
  } else {
    y = pre_y;
    H = pre_H;
    R = pre_R;
  }
  // get modified H
  H_mod_fun(in_x, in_H_mod);
  DEM H_mod(in_H_mod);
  XEM H_err = H * H_mod;

  // Do mahalobis distance test
  if (MAHA_TEST){
    XXM a = (H_err * P * H_err.transpose() + R).inverse();
    double maha_dist = y.transpose() * a * y;
    if (maha_dist > MAHA_THRESHOLD){
      R = 1.0e16 * R;
    }
  }

  // Outlier resilient weighting
  double weight = 1;//(1.5)/(1 + y.squaredNorm()/R.sum());

  // kalman gains and I_KH
  XXM S = ((H_err * P) * H_err.transpose()) + R/weight;
  XEM KT = S.fullPivLu().solve(H_err * P.transpose());
  //EZM K = KT.transpose(); TODO: WHY DOES THIS NOT COMPILE?
  //EZM K = S.fullPivLu().solve(H_err * P.transpose()).transpose();
  //std::cout << "Here is the matrix rot:\n" << K << std::endl;
  EEM I_KH = Eigen::Matrix<double, EDIM, EDIM>::Identity() - (KT.transpose() * H_err);

  // update state by injecting dx
  Eigen::Matrix<double, EDIM, 1> dx(delta_x);
  dx  = (KT.transpose() * y);
  memcpy(delta_x, dx.data(), EDIM * sizeof(double));
  err_fun(in_x, delta_x, x_new);
  Eigen::Matrix<double, DIM, 1> x(x_new);

  // update cov
  P = ((I_KH * P) * I_KH.transpose()) + ((KT.transpose() * R) * KT);

  // copy out state
  memcpy(in_x, x.data(), DIM * sizeof(double));
  memcpy(in_P, P.data(), EDIM * EDIM * sizeof(double));
  memcpy(in_z, y.data(), y.rows() * sizeof(double));
}




}
extern "C" {

void pose_update_4(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<3, 3, 0>(in_x, in_P, h_4, H_4, NULL, in_z, in_R, in_ea, MAHA_THRESH_4);
}
void pose_update_10(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<3, 3, 0>(in_x, in_P, h_10, H_10, NULL, in_z, in_R, in_ea, MAHA_THRESH_10);
}
void pose_update_13(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<3, 3, 0>(in_x, in_P, h_13, H_13, NULL, in_z, in_R, in_ea, MAHA_THRESH_13);
}
void pose_update_14(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<3, 3, 0>(in_x, in_P, h_14, H_14, NULL, in_z, in_R, in_ea, MAHA_THRESH_14);
}
void pose_err_fun(double *nom_x, double *delta_x, double *out_7141969593625333865) {
  err_fun(nom_x, delta_x, out_7141969593625333865);
}
void pose_inv_err_fun(double *nom_x, double *true_x, double *out_2172214215055226729) {
  inv_err_fun(nom_x, true_x, out_2172214215055226729);
}
void pose_H_mod_fun(double *state, double *out_2808286848722604598) {
  H_mod_fun(state, out_2808286848722604598);
}
void pose_f_fun(double *state, double dt, double *out_8010051902915295729) {
  f_fun(state,  dt, out_8010051902915295729);
}
void pose_F_fun(double *state, double dt, double *out_2306350305060553715) {
  F_fun(state,  dt, out_2306350305060553715);
}
void pose_h_4(double *state, double *unused, double *out_2488208129160516195) {
  h_4(state, unused, out_2488208129160516195);
}
void pose_H_4(double *state, double *unused, double *out_6694095558929125676) {
  H_4(state, unused, out_6694095558929125676);
}
void pose_h_10(double *state, double *unused, double *out_5156718307535263851) {
  h_10(state, unused, out_5156718307535263851);
}
void pose_H_10(double *state, double *unused, double *out_3838175562507008774) {
  H_10(state, unused, out_3838175562507008774);
}
void pose_h_13(double *state, double *unused, double *out_1465623408622798120) {
  h_13(state, unused, out_1465623408622798120);
}
void pose_H_13(double *state, double *unused, double *out_8540374689448093139) {
  H_13(state, unused, out_8540374689448093139);
}
void pose_h_14(double *state, double *unused, double *out_1047376635733848341) {
  h_14(state, unused, out_1047376635733848341);
}
void pose_H_14(double *state, double *unused, double *out_7789407658440941411) {
  H_14(state, unused, out_7789407658440941411);
}
void pose_predict(double *in_x, double *in_P, double *in_Q, double dt) {
  predict(in_x, in_P, in_Q, dt);
}
}

const EKF pose = {
  .name = "pose",
  .kinds = { 4, 10, 13, 14 },
  .feature_kinds = {  },
  .f_fun = pose_f_fun,
  .F_fun = pose_F_fun,
  .err_fun = pose_err_fun,
  .inv_err_fun = pose_inv_err_fun,
  .H_mod_fun = pose_H_mod_fun,
  .predict = pose_predict,
  .hs = {
    { 4, pose_h_4 },
    { 10, pose_h_10 },
    { 13, pose_h_13 },
    { 14, pose_h_14 },
  },
  .Hs = {
    { 4, pose_H_4 },
    { 10, pose_H_10 },
    { 13, pose_H_13 },
    { 14, pose_H_14 },
  },
  .updates = {
    { 4, pose_update_4 },
    { 10, pose_update_10 },
    { 13, pose_update_13 },
    { 14, pose_update_14 },
  },
  .Hes = {
  },
  .sets = {
  },
  .extra_routines = {
  },
};

ekf_lib_init(pose)
