#pragma once
#include "rednose/helpers/ekf.h"
extern "C" {
void car_update_25(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_24(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_30(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_26(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_27(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_29(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_28(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_update_31(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea);
void car_err_fun(double *nom_x, double *delta_x, double *out_7441218879486469583);
void car_inv_err_fun(double *nom_x, double *true_x, double *out_5517753781401860532);
void car_H_mod_fun(double *state, double *out_2845541678227935252);
void car_f_fun(double *state, double dt, double *out_5165470621376625722);
void car_F_fun(double *state, double dt, double *out_6711271394827093681);
void car_h_25(double *state, double *unused, double *out_186458940301206153);
void car_H_25(double *state, double *unused, double *out_6347646547684301985);
void car_h_24(double *state, double *unused, double *out_1629799812103099950);
void car_H_24(double *state, double *unused, double *out_8520296146689801551);
void car_h_30(double *state, double *unused, double *out_7694813710452843032);
void car_H_30(double *state, double *unused, double *out_3829313589177053358);
void car_h_26(double *state, double *unused, double *out_6867263877601886213);
void car_H_26(double *state, double *unused, double *out_3043120577923501384);
void car_h_27(double *state, double *unused, double *out_4815214327359639492);
void car_H_27(double *state, double *unused, double *out_6004076900977478269);
void car_h_29(double *state, double *unused, double *out_8452663855613661842);
void car_H_29(double *state, double *unused, double *out_3319082244862661174);
void car_h_28(double *state, double *unused, double *out_4166754844647201273);
void car_H_28(double *state, double *unused, double *out_8401481261932191748);
void car_h_31(double *state, double *unused, double *out_1264172452327677014);
void car_H_31(double *state, double *unused, double *out_3669328680156852860);
void car_predict(double *in_x, double *in_P, double *in_Q, double dt);
void car_set_rotational_inertia(double x);
void car_set_center_to_front(double x);
void car_set_center_to_rear(double x);
void car_set_stiffness_front(double x);
void car_set_stiffness_rear(double x);
}