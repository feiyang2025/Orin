#pragma once
#include "rednose/helpers/ekf.h"
extern "C" {
void pose_update_4(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void pose_update_10(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void pose_update_13(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void pose_update_14(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void pose_err_fun(double *nom_x, double *delta_x, double *out_7141969593625333865);
void pose_inv_err_fun(double *nom_x, double *true_x, double *out_2172214215055226729);
void pose_H_mod_fun(double *state, double *out_2808286848722604598);
void pose_f_fun(double *state, double dt, double *out_8010051902915295729);
void pose_F_fun(double *state, double dt, double *out_2306350305060553715);
void pose_h_4(double *state, double *unused, double *out_2488208129160516195);
void pose_H_4(double *state, double *unused, double *out_6694095558929125676);
void pose_h_10(double *state, double *unused, double *out_5156718307535263851);
void pose_H_10(double *state, double *unused, double *out_3838175562507008774);
void pose_h_13(double *state, double *unused, double *out_1465623408622798120);
void pose_H_13(double *state, double *unused, double *out_8540374689448093139);
void pose_h_14(double *state, double *unused, double *out_1047376635733848341);
void pose_H_14(double *state, double *unused, double *out_7789407658440941411);
void pose_predict(double *in_x, double *in_P, double *in_Q, double dt);
}