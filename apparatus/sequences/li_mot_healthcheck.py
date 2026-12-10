from labscript import start, stop, add_time_marker, wait
from apparatus.connection_table import ConnectionTable
from apparatus.sequences.li_subsequences import *

if __name__ == '__main__':
    ct = ConnectionTable()

    start()

    t = 10e-6

    t = ct.digital_jiggle(t)
    ct.set_background(t)

    # pause for line trigger at 1ms
    t = 0.001
    ct.Li_MOT_Shutter__b1c31.go_low(t)
    ct.Li_Rep_Shutter__b2c01.go_low(t)
    ct.Li_Zeeman_Shutter__b2c03.go_low(t)
    add_time_marker(t, "Waiting for line trigger")
    wait('line_trigger', t, timeout=0.1)

    #turn off the MOT first
    # ct.Cs_Rep_Shutter__b1c12.disable(t+0.01)
    # t = 0.1

    add_time_marker(t, 'Li_MOT_Loading')
    t = Li_MOT_Loading(t, ct)

    # end sequence
    t += 0.001
    # ct.set_background(t)
    # t += 0.001
    stop(t)