- **The read-back holds a residual SE plane to 7.4e-7** (#643), not 2⁻¹⁰:
  the engine moves each intercept within 5e-7 of its factor and every SE beside
  it is `float32`, so 2⁻¹⁰ would pass OGS-00009's ukb-b-588 and ukb-b-1998,
  whose factors differ by 0.086%, exchanged. A `float16` plane keeps 2⁻¹⁰; the
  bound a read-back used is recorded as its `rtol`.
