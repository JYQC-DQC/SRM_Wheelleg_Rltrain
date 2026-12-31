/* Appended to the exported RapidWM core by feedback_c.py. Units follow the J001 8 x 22 history. */
static inline float rw_clip(float v, float lo, float hi) {
    return fminf(hi, fmaxf(lo, v));
}

static inline float rw_unit(float v) { return rw_clip(v,0.0f,1.0f); }
static inline float rw_pair(const float *x) { return 0.5f*(x[0]+x[1]); }
static inline float rw_mean4(const float *x) { return 0.25f*(x[0]+x[1]+x[2]+x[3]); }
static inline float rw_len(const float *x) { return 0.5f*(x[1]+x[3]-x[0]-x[2]); }

static inline float rw_filter(const float *w, const float *feat, int n) {
    float z=0.0f;
    for(int i=0;i<n;++i) z+=w[i]*rw_clip(feat[i],-2.0f,2.0f);
    return tanhf(z);
}

static inline void rw_slip(const float *o, const float *g, const float *a, float *out, int mirror) {
    float x[120], h[128], l[64];
    for(int t=0;t<5;++t) {
        const float *frame=o+(t+3)*22;
        for(int j=0;j<22;++j) {
            float v=mirror?rl_reflect(frame,RL_M_OBS[j]):frame[j];
            float scale=(j>=4&&j<10)?0.1f:((j>=10&&j<13)||j>=16)?0.5f:1.0f;
            x[t*22+j]=v*scale;
        }
    }
    x[110]=g[0];
    x[111]=mirror?-g[1]:g[1];
    x[112]=mirror?-0.5f*g[2]:0.5f*g[2];
    x[113]=(g[3]-0.24f)*10.0f;
    for(int j=0;j<6;++j) x[114+j]=0.5f*(mirror?rl_reflect(a,RL_M_ACT[j]):a[j]);
    rl_linear(x,120,RW_AD_W0,RW_AD_B0,h,128,1);
    rl_linear(h,128,RW_AD_W2,RW_AD_B2,l,64,1);
    rl_linear(l,64,RW_AD_W4,RW_AD_B4,h,32,1);
    rl_linear(h,32,RW_AD_W6,RW_AD_B6,out,6,0);
}

static inline void rl_policy_step(const float *o, const float *g, float *a) {
    const float *cur=o+7*22;
    float m[22]={0}, fold=0.f, wheelabs=0.f, lean=0.f, spin=0.f, reach=0.f;
    for(int i=0;i<8;++i) {
        const float *t=o+i*22;
        for(int j=0;j<22;++j) m[j]+=0.125f*t[j];
        fold+=0.125f*fmaxf(fabsf(rw_pair(t)+t[13]),fabsf(rw_pair(t+2)+t[13]));
        wheelabs+=0.0625f*(fabsf(t[8])+fabsf(t[9]));
        lean+=0.125f*fabsf(t[13]);
        spin+=0.125f*fabsf(t[11]);
        reach+=0.125f*fabsf(rw_mean4(t)+t[13]);
    }
    const float vx=g[0], speed=fabsf(vx), sign=(vx>0)-(vx<0), yaw=fabsf(g[2]);
    const float pulse=rw_unit(2.f*g[4]), ordinary=rw_unit(1.f-2.f*g[4]);
    float air=0.f;
#if RW_LAND
    air=pulse;
    for(int i=1;i<5;++i) air=fmaxf(air,rw_unit(fabsf(g[5*i+3]-g[3])/0.003f));
#endif
    const float tuck=rw_unit((fold-RW_SUPPORT[0])/(RW_SUPPORT[1]-RW_SUPPORT[0]))*ordinary;
    float goal[25], raw[6], before[6];
    for(int i=0;i<25;++i) {
        float z=g[i];
        if(i%5<3) z*=1.f-tuck;
        if(i%5==3) z+=(0.2225f-z)*tuck;
        goal[i]=z+air*(g[i]-z);
    }
    rw_core(o,goal,raw);
    const float avg=rw_pair(m+8), swing=rw_mean4(m), pitch=m[13];
    const float accel=rw_pair(cur+8)-rw_pair(o+8);
    const float turn=fmaxf(fabsf(m[10]),fmaxf(fabsf(m[11]),fabsf(m[12])));
    const float tilt=fmaxf(fabsf(rw_pair(m)),fabsf(rw_pair(m+2)));
    const float idle=rw_unit(1.f-fmaxf(fmaxf((wheelabs-.7f)/2.f,(turn-.15f)/.6f),
                         fmaxf((tilt-.25f)/.25f,speed/.12f+yaw/.5f+fabsf(g[4])*2.f)));
    const float hf[9]={avg/.35f,m[11]/.025f,rw_mean4(m+4)/.06f,rw_pair(m+20)/.08f,
                       accel/.12f,pitch/.04f,swing/.06f,(g[3]-.22f)/.08f,1.f};
    const float idle_hip=.035f*idle*rw_filter(RW_STEADY,hf,9);
    const float idle_wheel=.085f*idle*rw_filter(RW_STEADY+9,hf,9);
    for(int i=0;i<6;++i) before[i]=raw[i]+(i<4?idle_hip:idle_wheel);
    const float theta=cur[13]*sign, w=rw_pair(cur+8)*.06f*sign, delta=w-avg*.06f*sign;
    const float q=rw_mean4(cur)*sign, rate=cur[11]*sign, dq=rw_len(cur+4);
    const float evidence=rw_unit(fmaxf(fmaxf((fabsf(theta)-.08f)/.19f,(fabsf(rate)-.58f)/1.8f),
        fmaxf((fabsf(q)-.22f)/.4f,fmaxf((fabsf(dq)-2.f)/8.f,(fabsf(delta)-.55f)/1.1f))));
    const float gate=rw_unit((speed-.20f)/.45f)*rw_unit(1.f-yaw/3.f)*ordinary*evidence;
    const float tf[15]={theta/.25f,rate/3.f,m[11]*sign/2.5f,q/.45f,rw_mean4(cur+4)*sign/5.f,
        (rw_len(cur)-.95f)/.5f,dq/9.f,(w-speed)/1.8f,delta/1.5f,(rw_pair(before+4)*.6f*sign-w)/1.4f,
        fmaxf(theta,0.f)/.2f,fmaxf(q,0.f)/.4f,(g[3]-.24f)/.06f,speed-1.25f,1.f};
    const float *weights=RW_TRAVEL+(vx<0?45:0);
    float hip=.75f*rw_filter(weights,tf,15)*gate*sign;
    float stretch=.8f*rw_filter(weights+15,tf,15)*gate;
    float wheels=2.25f*rw_filter(weights+30,tf,15)*gate*sign;
    for(int i=0;i<6;++i) a[i]=rw_clip(before[i]+(i>=4?wheels:hip+((i%2)?stretch:-stretch)),-6.8f,6.8f);
    const float demand=rw_unit((-vx-.18f)/.72f)*rw_unit((2.65f+vx)/.65f)*rw_unit(1.f-yaw/3.f)*ordinary;
    float gain=RW_CONTROLS[0]*demand*rw_unit((RW_CONTROLS[1]-fold)/RW_CONTROLS[2]);
    gain*=rw_unit(1.f-fmaxf(-vx-RW_BLEND[1],0.f)/RW_BLEND[2])*(1.f-RW_BLEND[3]*(1.f-gate));
    if(gain!=0.f) {
        float left[6],right[6];
        rw_slip(o,g,a,left,0);
        rw_slip(o,g,a,right,1);
        for(int i=0;i<6;++i) a[i]+=gain*(left[i]+RW_BLEND[0]*(rl_reflect(right,RL_M_ACT[i])-left[i]));
    }
    const float v=avg*.06f, lag=vx-v;
    const float live=ordinary*rw_unit(1.f-yaw/6.f)*rw_unit((.82f-fabsf(swing+pitch))/.38f)*rw_unit((.65f-fabsf(pitch))/.32f);
    const float moving=rw_unit(speed/.65f)*live;
    const float brake=rw_unit(1.f-speed/.35f)*rw_unit((fabsf(v)-.23f)/.5f)*live;
    const float df[10]={lag,pitch*5.f,m[11]*.7f,swing*2.f,accel*.12f,vx*.4f,lag*sign,
                        speed*.5f,rw_mean4(m+4)*.35f,v-rw_pair(m+20)*.6f};
    hip=.24f*(moving*rw_filter(RW_RESPONSE,df,10)+brake*rw_filter(RW_RESPONSE+20,df,10));
    wheels=1.2f*(moving*rw_filter(RW_RESPONSE+10,df,10)+brake*rw_filter(RW_RESPONSE+30,df,10));
    const float down=rw_unit((fold-RW_RELIEF[0])/(RW_RELIEF[1]-RW_RELIEF[0]));
    const float inhibit=rw_unit((lean-.37f)/.26f)*rw_unit((wheelabs-37.f)/18.f)*rw_unit(1.f-spin/1.5f);
    for(int i=0;i<6;++i) {
        a[i]+=i<4?hip:wheels;
        a[i]+=down*(rw_clip(before[i],-6.8f,6.8f)-a[i]);
        if(i<4) a[i]-=RW_RELIEF[3]*inhibit*cur[13];
        else a[i]*=1.f-RW_RELIEF[2]*inhibit;
    }
#if RW_RECOVER
    const float recover=fmaxf(rw_unit((lean-.30f)/.24f),rw_unit((reach-.56f)/.40f))*rw_unit((2.20f-spin)/1.65f)*ordinary;
    const float st=swing+pitch;
    const float rf[13]={swing,pitch*1.5f,m[11]*.5f,rw_len(m)-.9f,avg/55.f,rw_pair(a+4)/6.f,
              rw_mean4(m+4)*.4f,m[15]+1.f,vx*.5f,avg/55.f*st,fabsf(st),fabsf(pitch),1.f};
    hip=1.7f*rw_filter(RW_RIGHTING,rf,13)*recover;
    stretch=1.7f*rw_filter(RW_RIGHTING+13,rf,13)*recover;
    wheels=6.8f*rw_filter(RW_RIGHTING+26,rf,13)*recover;
    for(int i=0;i<6;++i) a[i]+=i>=4?wheels:hip+((i%2)?stretch:-stretch);
#endif
#if RW_LAND
    for(int i=0;i<6;++i) a[i]+=air*(rw_clip(raw[i],-6.8f,6.8f)-a[i]);
#endif
#if RW_LEAP
    const float push=rw_unit(2.f*g[4]-1.f), early=1.f-push, fast=speed/2.7f;
    const float jf[18]={early,early*(.20f-g[3])/.07f,early*fast,early*(g[24]-.5f)*2.f,
            push,push*(g[3]-.36f)/.25f,push*(g[23]-g[3])/.16f,push*fast,
            (rw_len(cur)-.8f)/.7f,rw_len(cur+4)/18.f,cur[11]/3.f,cur[13]*5.f,rw_mean4(cur)*3.f,
            rw_mean4(cur+4)/6.f,vx/2.7f,rw_pair(cur+8)/42.f,rw_pair(a+4)/5.f,rw_len(a)/4.f};
    hip=.46f*rw_filter(RW_LAUNCH,jf,18)*pulse;
    stretch=1.5f*rw_filter(RW_LAUNCH+18,jf,18)*pulse;
    wheels=2.f*rw_filter(RW_LAUNCH+36,jf,18)*pulse;
    for(int i=0;i<6;++i) a[i]+=i>=4?wheels:hip+((i%2)?stretch:-stretch);
#else
    (void)pulse;
#endif
#if RW_FLIGHT
    const float dh=g[23]-g[3], crouch=rw_unit(1.f-fabsf(2.f*g[4]-1.f));
    const float ramp=rw_unit(dh/.004f)*ordinary;
    const float flight=rw_unit(crouch+push+ramp)*rw_unit((vx-.35f)/1.10f);
    const float fast_approach=(vx-2.2f)/.65f;
    const float ascent=rw_unit(dh/.075f)*push, descent=rw_unit(-dh/.075f)*push;
    const float af[18]={crouch,crouch*(.19f-g[3])/.06f,crouch*(g[24]-.5f)*2.f,
         ascent,rw_unit(push-ascent-descent),descent,ramp,ramp*(g[3]-.175f)/.04f,
         fast_approach*push,fast_approach*ramp,fast_approach*crouch,
         (rw_len(cur)-.8f)/.75f,rw_len(cur+4)/18.f,cur[13]*6.f,cur[11]/3.f,
         rw_mean4(cur)*3.f,rw_mean4(cur+4)/5.f,(rw_pair(cur+8)*.06f-vx)/1.2f};
    hip=.46f*rw_filter(RW_AIR_CONTROL,af,18)*flight;
    stretch=1.65f*rw_filter(RW_AIR_CONTROL+18,af,18)*flight;
    wheels=2.4f*rw_filter(RW_AIR_CONTROL+36,af,18)*flight;
    for(int i=0;i<6;++i) a[i]+=i>=4?wheels:hip+((i%2)?stretch:-stretch);
#endif
}
