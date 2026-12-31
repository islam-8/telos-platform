# Link-adaptation benchmark

20,000 one-step decisions per scenario on a time-varying SNR trace (mean SNR 6-26 dB, shadowing, Rician fading); the controllers see only a delayed, noisy SNR estimate and ACK/NACK feedback. Goodput is relative to the oracle.

## calibrated estimator

| Controller | Goodput (kb/s) | vs oracle | First-tx BLER | Mean MCS |
|---|---:|---:|---:|---:|
| fixed (hindsight MCS 6) | 469.9 | 63% | 60.8% | 6.00 |
| threshold | 695.3 | 94% | 14.9% | 4.10 |
| olla | 659.3 | 89% | 12.4% | 3.71 |
| bandit | 686.9 | 92% | 22.7% | 4.37 |
| oracle | 743.3 | 100% | 8.4% | 4.11 |

## optimistic estimator (+3 dB)

| Controller | Goodput (kb/s) | vs oracle | First-tx BLER | Mean MCS |
|---|---:|---:|---:|---:|
| fixed (hindsight MCS 6) | 469.9 | 63% | 60.8% | 6.00 |
| threshold | 598.0 | 80% | 40.6% | 4.85 |
| olla | 642.2 | 86% | 12.7% | 3.64 |
| bandit | 660.3 | 89% | 25.8% | 4.41 |
| oracle | 743.3 | 100% | 8.4% | 4.11 |

## pessimistic estimator (-3 dB)

| Controller | Goodput (kb/s) | vs oracle | First-tx BLER | Mean MCS |
|---|---:|---:|---:|---:|
| fixed (hindsight MCS 6) | 469.9 | 63% | 60.8% | 6.00 |
| threshold | 606.7 | 82% | 8.8% | 3.30 |
| olla | 636.1 | 86% | 12.2% | 3.56 |
| bandit | 667.0 | 90% | 21.1% | 4.21 |
| oracle | 743.3 | 100% | 8.4% | 4.11 |

