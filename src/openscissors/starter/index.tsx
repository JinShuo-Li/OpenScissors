import React from 'react';
import {
  AbsoluteFill, Composition, Easing, Loop, Sequence, interpolate, interpolateColors,
  registerRoot, spring, useCurrentFrame, useVideoConfig,
} from 'remotion';
import {evolvePath} from '@remotion/paths';
import {TransitionSeries, linearTiming} from '@remotion/transitions';
import {slide} from '@remotion/transitions/slide';

const defaults = {
  title: 'The moving image', label: 'OPENSCISSORS    /    01',
  accent: '#a9f2d4', ink: '#10231f', font: 'Arial, sans-serif',
  width: 1920, height: 1080, fps: 30, frames: 120,
};
type Props = typeof defaults;
const clamp = {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'} as const;

const Pulse = ({color}: {color: string}) => {
  const frame = useCurrentFrame();
  return <div style={{width: 14, height: 14, borderRadius: 14, background: color,
    opacity: interpolate(frame, [0, 15, 30], [.35, 1, .35], clamp)}}/>;
};

const LowerThird = ({title, label, ink, accent, font}: Props) => {
  const frame = useCurrentFrame();
  const {fps, width, height, durationInFrames} = useVideoConfig();
  const enter = spring({frame, fps, config: {mass: .8, damping: 19, stiffness: 155}});
  const exit = interpolate(frame, [durationInFrames - Math.min(14, durationInFrames / 3),
    durationInFrames], [1, 0], {...clamp, easing: Easing.in(Easing.cubic)});
  const line = 'M 0 4 L 630 4';
  const unit = Math.min(width / 1920, height / 1080);
  return <AbsoluteFill style={{fontFamily: font}}>
    <div style={{position: 'absolute', left: width*.06, bottom: height*.1,
      transformOrigin: 'left bottom', transform: `scale(${unit}) translateX(${(enter-1)*80}px)`,
      opacity: enter * exit}}>
      <div style={{background: ink, color: accent, padding: '30px 42px 26px'}}>
        <div style={{display: 'flex', gap: 16, alignItems: 'center', letterSpacing: 3, fontSize: 22}}>
          <Loop durationInFrames={30} layout="none"><Pulse color={accent}/></Loop>{label}
        </div>
        <Sequence from={3} layout="none">
          <div style={{fontSize: Math.min(64, 1280 / Math.max(title.length, 1)),
            marginTop: 10, fontWeight: 700, color: 'white'}}>{title}</div>
        </Sequence>
      </div>
      <svg style={{display: 'block'}} width={630} height={8}>
        <path d={line} stroke={accent} strokeWidth={8} {...evolvePath(Math.min(1, enter), line)}/>
      </svg>
    </div>
  </AbsoluteFill>;
};

const Chapter = (props: Props) => {
  const {durationInFrames: d, width} = useVideoConfig();
  const frame = useCurrentFrame();
  const {title, label, accent, ink, font} = props;
  const mid = Math.floor(d * .42);
  const overlap = Math.min(15, Math.floor(d/4));
  const layout: React.CSSProperties = {alignItems:'center', justifyContent:'center',
    fontFamily:font, fontSize:width*.055, fontWeight:700};
  return <TransitionSeries>
    <TransitionSeries.Sequence durationInFrames={mid+overlap}>
      <AbsoluteFill style={{...layout, backgroundColor:accent, color:ink}}>{label}</AbsoluteFill>
    </TransitionSeries.Sequence>
    <TransitionSeries.Transition presentation={slide({direction:'from-bottom'})}
      timing={linearTiming({durationInFrames:overlap})}/>
    <TransitionSeries.Sequence durationInFrames={d-mid}>
      <AbsoluteFill style={{...layout, color:accent,
        backgroundColor: interpolateColors(frame,[mid,d],[ink,'#000000'])}}>{title}</AbsoluteFill>
    </TransitionSeries.Sequence>
  </TransitionSeries>;
};

const Root = () => <>
  {[['LowerThird', LowerThird], ['Chapter', Chapter]].map(([name, component]) =>
    <Composition key={String(name)} id={String(name)} component={component as React.FC<Props>}
      width={defaults.width} height={defaults.height} fps={defaults.fps}
      durationInFrames={defaults.frames} defaultProps={defaults}
      calculateMetadata={({props}) => ({width:props.width, height:props.height,
        fps:props.fps, durationInFrames:Math.max(8,props.frames)})}/>)}
</>;

registerRoot(Root);
