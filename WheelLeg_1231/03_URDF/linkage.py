"""Joint values for the 1231 wheel-legged robot. Input in rad, output in rad or m.
Pass these positions together to a URDF viewer or robot_state_publisher.
No external dependencies. This is a geometric solver, not a hardware controller.
"""
from math import sin,cos,sqrt,atan2,pi
K=complex(-208.4215473903931,-25.69938877471746)
S=complex(-9.527468099366075,-50.102169130841915)
T=complex(-172.3374713642351,-58.30268863939433)
B=complex(-157.714419816198,35.60931423666041)
C=complex(.907642222505892,-87.04118500086159)
D=complex(114.25950755910708,-13.7175556259255)
E=complex(-112.5476355908122,-13.87766993834725)
F=complex(-253.5883316157787,23.78759540028987)
W=complex(0,-160.10347570437372)
QMAX=1.14274534477

def rotation(q):return complex(cos(q),-sin(q))
def angle(v):return -atan2(v.imag,v.real)
def leg(side,knee=0.0,hip=None,wheel=0.0):
    """If hip is omitted, keep the hub vertically below the hip pivot."""
    if side not in ('left','right') or not 0<=knee<=QMAX: raise ValueError('side or knee angle outside range')
    r=rotation(knee)
    if hip is None:hip=pi/2-angle(K+(W-K)*r)
    c=E+(C-E)*r
    along=(abs(c)**2+abs(D)**2-abs(D-C)**2)/(2*abs(c))
    d=(along+1j*sqrt(abs(D)**2-along**2))*c/abs(c)
    crank=hip+angle(d/D)
    spring=K+(T-K)*r-S
    a={'hip':hip,'knee':knee,'rear_link':knee,'parallel_link':-knee,
       'front_link':angle((d-c)/(D-C))-knee,'crank':crank,
       'spring_rod':angle(spring/(T-S)),'spring_barrel':(abs(spring)-abs(T-S))/1000,
       'drive_wheel':wheel,'front_sprocket':crank,'rear_sprocket':hip}
    return {side+'_'+k+'_joint':(v if abs(v)>1e-12 else 0.0) for k,v in a.items()}

def pose(knee=0.0,yaw=0.0,spin=0.0,pitch=0.0):
    """Symmetric vertical extension. Raise the parent frame by dz to keep z=0 contact."""
    joints={**leg('left',knee,wheel=spin),**leg('right',knee,wheel=spin),'gimbal_yaw_joint':yaw,'gimbal_pitch_joint':pitch,'gimbal_crank_joint':pitch,'gimbal_rod_joint':-pitch}
    dz=(abs(K+(W-K)*rotation(knee))-abs(W))/1000
    return joints,dz
if __name__=='__main__':
    import json,sys
    q,dz=pose(*[float(x) for x in sys.argv[1:]])
    print(json.dumps({'base_footprint_z_m':dz,'joints':q},indent=2))

