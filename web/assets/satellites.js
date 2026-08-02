/* The tool satellites: one labelled solid per live tool call, orbiting the orb, with the
   traffic between them drawn as it happens.

   The orb says how Aria feels. These say what she is reaching for. Everything here is a fact
   about the call, not decoration — and the first pass got that right while being illegible,
   which is its own kind of wrong. Twenty pixels of additively-blended solid spinning at 230°
   a second is not a shape anybody can name; it's a fleck. So, deliberately:

     BIG      ~40px, not ~20px. A shape you can't identify carries no information.
     SLOW     ~25°/s, not ~230°/s. Fast spin destroys silhouette; it doesn't imply urgency.
     EDGED    a dim solid inside bright edge lines, so the form reads against the bloom
              instead of dissolving into it.
     NAMED    an HTML label rides along beside each one. The shape is the glanceable layer,
              the name is the certain one — you should never have to guess.

   What each thing means:

     shape       the tool's family (server/pipeline.py) — a torus is music, a gem is memory
     colour      the same family, so shape and colour always agree
     count       how many calls the model asked for in one round
     distance    the phase: waiting close in → working out at the orbit → resolved
     spin        faster while the handler is actually running
     particles   traffic. Streaming outward while the call runs (Aria reaching out), then
                 rushing back into the core when the answer lands.
     exit        absorbed into the core on success; cracked and flung outward on failure

   Reads activity.js every frame and owns nothing but meshes and label nodes. */
import { activity } from './activity.js';
import { FAMILIES } from './contract.js';
import { $, esc } from './util.js';

/* Sizes are tuned against the orb, not in the abstract: the core sits at radius ~1.0, its
   noise displacement pushes the silhouette to ~1.25, and the nebula shell reaches ~1.9. A
   satellite has to clear all of that or it reads as a lump stuck to the orb. */
const ORBIT = 3.15;
const SPAWN = 1.2;              // born just off the core's surface
const FLY = 0.055;              // ease toward the orbit slot
const EXIT_MS = 1000;
const MAX = 10;                 // beyond this the ring is noise, not information
const DIM = 0.4;                // opacity while "decided" — present, not yet working
const SPIN = 0.42;              // radians/second at rest. Time-based, so it is frame-rate
const SPIN_WORKING = 1.7;       // independent — the old per-frame version ran 2x on 120Hz.
const DRIFT = 0.1;              // how fast the whole ring orbits (rad/s)
const TRAIL = 16;               // particles per call. Ten calls = 160 points: nothing.

/** Family -> {solid, edges}. Built once and shared across every satellite of that family. */
function geometries(THREE) {
  const of = (solid) => ({ solid, edges: new THREE.EdgesGeometry(solid, 18) });
  return {
    octahedron: of(new THREE.OctahedronGeometry(0.19)),
    torus: of(new THREE.TorusGeometry(0.16, 0.058, 10, 24)),
    torusknot: of(new THREE.TorusKnotGeometry(0.125, 0.042, 52, 10)),
    box: of(new THREE.BoxGeometry(0.27, 0.27, 0.27)),
    dodecahedron: of(new THREE.DodecahedronGeometry(0.19)),
    cylinder: of(new THREE.CylinderGeometry(0.17, 0.17, 0.17, 20)),
    icosahedron: of(new THREE.IcosahedronGeometry(0.195)),
    tetrahedron: of(new THREE.TetrahedronGeometry(0.24)),
  };
}

export function createSatellites(THREE, world, camera) {
  const geo = geometries(THREE);
  const group = new THREE.Group();
  world.add(group);
  const layer = $('sats');             // the HTML label layer, projected each frame
  const probe = new THREE.Vector3();

  const live = new Map();              // call id -> satellite state
  let slots = 0;                       // monotonic: two calls never share an orbit angle

  function spawn(call) {
    const family = FAMILIES[call.family] || FAMILIES.other || {};
    const shape = geo[family.shape] || geo.octahedron;
    const color = new THREE.Color(family.hex || '#94a3b8');

    // A dim solid gives the form mass; the bright edges give it a silhouette the bloom
    // can't wash out. Additive on both, so they read as light rather than as a hole.
    const mesh = new THREE.Mesh(shape.solid, new THREE.MeshBasicMaterial({
      color, transparent: true, opacity: 0, depthWrite: false,
      blending: THREE.AdditiveBlending,
    }));
    const edges = new THREE.LineSegments(shape.edges, new THREE.LineBasicMaterial({
      color, transparent: true, opacity: 0, depthWrite: false,
      blending: THREE.AdditiveBlending,
    }));
    mesh.add(edges);

    // Golden angle around the orb, tilted by index — successive satellites never land next
    // to each other, so three at once are three you can count.
    const angle = slots * 2.399963;
    const tilt = ((slots % 5) - 2) * 0.3;
    slots += 1;
    const dir = new THREE.Vector3(Math.cos(angle) * Math.cos(tilt), Math.sin(tilt),
                                  Math.sin(angle) * Math.cos(tilt));
    mesh.position.copy(dir).multiplyScalar(SPAWN);
    group.add(mesh);

    // ---- the traffic: particles running along the core→satellite line ----
    const offsets = new Float32Array(TRAIL);
    for (let i = 0; i < TRAIL; i++) offsets[i] = i / TRAIL;
    const pgeo = new THREE.BufferGeometry();
    pgeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(TRAIL * 3), 3));
    const points = new THREE.Points(pgeo, new THREE.PointsMaterial({
      color, size: 0.075, transparent: true, opacity: 0, depthWrite: false,
      blending: THREE.AdditiveBlending,
    }));
    group.add(points);

    const label = document.createElement('div');
    label.className = 'sat';
    label.style.setProperty('--tone', family.hex || '#94a3b8');
    if (layer) layer.appendChild(label);

    return { mesh, edges, points, pgeo, offsets, label, dir, angle,
             spin: SPIN * (0.8 + (slots % 4) * 0.16), exit: 0, flow: 0, phase: call.phase };
  }

  function release(sat) {
    group.remove(sat.mesh);
    group.remove(sat.points);
    sat.mesh.material.dispose();
    sat.edges.material.dispose();
    sat.points.material.dispose();
    sat.pgeo.dispose();               // geometries above are shared; this one is per-call
    sat.label.remove();
  }

  /** Walk the trail along the core→satellite line. `dir` is +1 outward (a call going out)
      or -1 inward (an answer coming back). */
  function flow(sat, dt, dir, speed, spread) {
    const pos = sat.pgeo.attributes.position.array;
    const target = sat.mesh.position;
    for (let i = 0; i < TRAIL; i++) {
      sat.offsets[i] = (sat.offsets[i] + dt * speed * dir + 1) % 1;
      const t = 0.18 + sat.offsets[i] * spread;      // start outside the core's surface
      pos[i * 3] = target.x * t;
      pos[i * 3 + 1] = target.y * t;
      pos[i * 3 + 2] = target.z * t;
    }
    sat.pgeo.attributes.position.needsUpdate = true;
  }

  /** Put the label where the satellite is, and hide it when the orb is in the way. */
  function place(sat, call) {
    if (!layer) return;
    sat.mesh.getWorldPosition(probe);
    const behind = probe.z < -0.35;                  // the orb occludes it: don't compete
    probe.project(camera);
    if (probe.z > 1 || behind) {
      sat.label.style.opacity = '0';
      return;
    }
    const x = (probe.x * 0.5 + 0.5) * layer.clientWidth;
    const y = (-probe.y * 0.5 + 0.5) * layer.clientHeight;
    // Clear of the shape, not on top of it: the solids run ~40px, so the label sits below
    // the lower edge rather than clipping it.
    sat.label.style.transform = 'translate(-50%,-50%) translate(' + x + 'px,' + (y + 42) + 'px)';
    sat.label.style.opacity = sat.exit ? '0' : call.phase === 'running' ? '1' : '.5';
    const text = call.name || '';
    if (sat.label.dataset.text !== text) {
      sat.label.dataset.text = text;
      sat.label.innerHTML = '<i></i>' + esc(text);
    }
    sat.label.classList.toggle('working', call.phase === 'running');
  }

  /** One frame. `lv` is the audio level, so the ring breathes with the voice. */
  function update(dt, lv) {
    const seen = new Map();
    for (const call of activity.tools.slice(-MAX)) {
      seen.set(call.id, call);
      let sat = live.get(call.id);
      if (!sat) {
        sat = spawn(call);
        live.set(call.id, sat);
      }
      sat.phase = call.phase;
      if (call.phase === 'done' && !sat.exit) sat.exit = performance.now();
      sat.ok = call.ok !== false;
    }

    for (const [id, sat] of live) {
      const { mesh } = sat;
      const call = seen.get(id);
      // A call dropped from the model before it finished still gets a clean exit, so nothing
      // ever blinks out of existence.
      if (!call && !sat.exit) sat.exit = performance.now();

      if (sat.exit) {
        const t = Math.min(1, (performance.now() - sat.exit) / EXIT_MS);
        if (sat.ok) {
          // Success: the answer rushes back down the line and the shape is absorbed.
          mesh.position.lerp(sat.dir.clone().multiplyScalar(0.18), 0.075);
          setOpacity(sat, (1 - t) * 0.95);
          mesh.scale.setScalar(1 + t * 0.45);
          flow(sat, dt, -1, 2.4, 1);
          sat.points.material.opacity = (1 - t) * 0.9;
        } else {
          // Failure: thrown outward, tumbling, fading red.
          mesh.position.addScaledVector(sat.dir, dt * 1.5);
          mesh.rotation.x += dt * 5;
          mesh.rotation.z += dt * 3.6;
          setOpacity(sat, (1 - t) * 0.8);
          mesh.material.color.lerp(new THREE.Color('#ff5a5a'), 0.06);
          sat.points.material.opacity = 0;
        }
        if (call) place(sat, call);
        else sat.label.style.opacity = '0';
        if (t >= 1) {
          release(sat);
          live.delete(id);
        }
        continue;
      }

      // Working: fly out to the orbit and hold there, breathing with the audio.
      const working = sat.phase === 'running';
      const radius = ORBIT + (working ? lv * 0.25 : 0);
      mesh.position.lerp(sat.dir.clone().multiplyScalar(radius), FLY);
      // Time-based, so the shape turns at the same readable rate on a 60Hz and a 120Hz panel.
      const rate = sat.spin * (working ? SPIN_WORKING : 1);
      mesh.rotation.y += rate * dt;
      mesh.rotation.x += rate * 0.35 * dt;

      const target = working ? 0.95 : DIM;
      setOpacity(sat, mesh.material.opacity + (target - mesh.material.opacity) * 0.08);
      const scale = working ? 1 + Math.sin(performance.now() / 420 + sat.angle) * 0.07 : 0.88;
      mesh.scale.setScalar(mesh.scale.x + (scale - mesh.scale.x) * 0.1);

      // Traffic flows outward only while the handler is really running: a waiting call is
      // waiting, and drawing data moving would be a lie about what the server is doing.
      flow(sat, dt, 1, working ? 0.5 : 0.12, 0.82);
      const trail = working ? 0.85 : 0.18;
      sat.points.material.opacity += (trail - sat.points.material.opacity) * 0.08;

      place(sat, call);
    }

    group.rotation.y += dt * DRIFT;
  }

  function setOpacity(sat, value) {
    sat.mesh.material.opacity = value;
    sat.edges.material.opacity = Math.min(1, value * 1.45);   // edges lead the solid
  }

  return { update, group };
}
