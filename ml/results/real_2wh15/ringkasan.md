# Evaluasi ML (real, real_2wh15)

latih ['s1', 's2b'], uji ['s3']

Baris valid: latih 2753, uji 1374.

## MAE dan RMSE daya total (W)

| horizon_langkah | horizon_detik | model | n | MAE_semua | RMSE_semua | n_perpindahan | MAE_perpindahan | MAE_stabil |
|---|---|---|---|---|---|---|---|---|
| 1 | 5 | baseline_terakhir | 1371 | 0.354 | 2.415 | 34 | 11.415 | 0.072 |
| 1 | 5 | baseline_rata2 | 1371 | 2.117 | 5.135 | 34 | 11.396 | 1.881 |
| 1 | 5 | rf_total | 1371 | 0.546 | 2.280 | 34 | 10.788 | 0.286 |
| 1 | 5 | rf_jumlah_node | 1371 | 0.546 | 2.292 | 34 | 10.924 | 0.282 |
| 1 | 5 | rf_total_waktu | 1371 | 0.834 | 2.410 | 34 | 10.530 | 0.588 |
| 1 | 5 | rf_jumlah_node_waktu | 1371 | 0.810 | 2.400 | 34 | 10.550 | 0.562 |
| 6 | 30 | baseline_terakhir | 1357 | 2.003 | 5.959 | 179 | 14.479 | 0.107 |
| 6 | 30 | baseline_rata2 | 1357 | 3.714 | 7.455 | 179 | 14.475 | 2.079 |
| 6 | 30 | rf_total | 1357 | 2.827 | 5.817 | 179 | 12.539 | 1.351 |
| 6 | 30 | rf_jumlah_node | 1357 | 2.760 | 5.770 | 179 | 12.590 | 1.266 |
| 6 | 30 | rf_total_waktu | 1357 | 4.950 | 7.681 | 179 | 11.077 | 4.020 |
| 6 | 30 | rf_jumlah_node_waktu | 1357 | 4.827 | 7.508 | 179 | 10.684 | 3.937 |
| 12 | 60 | baseline_terakhir | 1345 | 3.985 | 8.445 | 352 | 14.833 | 0.139 |
| 12 | 60 | baseline_rata2 | 1345 | 5.403 | 9.368 | 352 | 14.696 | 2.109 |
| 12 | 60 | rf_total | 1345 | 5.157 | 8.231 | 352 | 12.608 | 2.516 |
| 12 | 60 | rf_jumlah_node | 1345 | 5.077 | 8.210 | 352 | 12.547 | 2.429 |
| 12 | 60 | rf_total_waktu | 1345 | 6.743 | 9.575 | 352 | 10.188 | 5.521 |
| 12 | 60 | rf_jumlah_node_waktu | 1345 | 7.190 | 10.037 | 352 | 10.101 | 6.158 |
| 36 | 180 | baseline_terakhir | 1308 | 8.823 | 12.869 | 766 | 14.943 | 0.175 |
| 36 | 180 | baseline_rata2 | 1308 | 9.042 | 12.747 | 766 | 14.128 | 1.853 |
| 36 | 180 | rf_total | 1308 | 8.081 | 10.866 | 766 | 10.454 | 4.728 |
| 36 | 180 | rf_jumlah_node | 1308 | 7.802 | 10.543 | 766 | 9.837 | 4.926 |
| 36 | 180 | rf_total_waktu | 1308 | 7.916 | 10.164 | 766 | 8.244 | 7.452 |
| 36 | 180 | rf_jumlah_node_waktu | 1308 | 8.313 | 10.470 | 766 | 8.324 | 8.296 |

## Selisih MAE terhadap baseline_terakhir (selang 95%)

| horizon_detik | model | selisih_MAE_vs_terakhir | CI95_bawah | CI95_atas |
|---|---|---|---|---|
| 5 | rf_total | 0.192 | 0.145 | 0.237 |
| 5 | rf_jumlah_node | 0.192 | 0.143 | 0.241 |
| 5 | rf_total_waktu | 0.481 | 0.325 | 0.696 |
| 5 | rf_jumlah_node_waktu | 0.456 | 0.291 | 0.655 |
| 30 | rf_total | 0.824 | 0.480 | 1.233 |
| 30 | rf_jumlah_node | 0.757 | 0.407 | 1.137 |
| 30 | rf_total_waktu | 2.948 | 1.924 | 4.211 |
| 30 | rf_jumlah_node_waktu | 2.824 | 1.740 | 4.020 |
| 60 | rf_total | 1.173 | 0.578 | 1.808 |
| 60 | rf_jumlah_node | 1.093 | 0.471 | 1.742 |
| 60 | rf_total_waktu | 2.758 | 1.293 | 4.240 |
| 60 | rf_jumlah_node_waktu | 3.205 | 1.738 | 4.997 |
| 180 | rf_total | -0.742 | -2.179 | 0.578 |
| 180 | rf_jumlah_node | -1.022 | -2.786 | 0.529 |
| 180 | rf_total_waktu | -0.907 | -2.644 | 1.094 |
| 180 | rf_jumlah_node_waktu | -0.511 | -2.432 | 1.830 |

## Estimasi waktu saldo habis (menit)

| model | n | n_habis_nyata | MAE_menit | RMSE_menit | bias_menit | MAE_menit_habis_nyata |
|---|---|---|---|---|---|---|
| baseline_konstan(median latih) | 926 | 552 | 2.679 | 4.037 | 2.679 | 4.494 |
| baseline_terakhir | 926 | 552 | 4.173 | 5.547 | -0.761 | 4.437 |
| baseline_rata2 | 926 | 552 | 4.347 | 5.620 | -0.602 | 4.587 |
| rf_total | 926 | 552 | 2.272 | 3.446 | 1.330 | 3.411 |
| rf_jumlah_node | 926 | 552 | 2.224 | 3.441 | 1.510 | 3.381 |
| rf_total_waktu | 926 | 552 | 2.521 | 3.359 | 0.520 | 3.019 |
| rf_jumlah_node_waktu | 926 | 552 | 2.364 | 3.249 | 0.368 | 2.965 |
