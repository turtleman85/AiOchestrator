import { defineConfig, type Plugin } from "vite";
import react, { reactCompilerPreset } from "@vitejs/plugin-react";
import babel from "@rolldown/plugin-babel";
import os from "node:os";

// 👀 읽기 전용 공유
//  - 이 PC 밖에서 들어온 요청은 /api 로 조회(GET)만 허용한다. 분석 실행·초기화 같은 POST 등은 403.
//  - "서버 PC 본인" = 127.0.0.1 / ::1 / 이 PC의 사내 IP. (http://10.x.x.x:5173 으로 접속해도 본인으로 인정)
//  - VIEW_ONLY_ALL=1 로 띄우면 본인도 읽기 전용으로 동작한다. (점검/테스트용)
function ownAddresses(): Set<string> {
	const addrs = new Set<string>(["127.0.0.1", "::1", "::ffff:127.0.0.1"]);
	for (const list of Object.values(os.networkInterfaces())) {
		for (const info of list ?? []) {
			addrs.add(info.address);
			if (info.family === "IPv4") addrs.add(`::ffff:${info.address}`);
		}
	}
	return addrs;
}

function viewOnlyForRemote(): Plugin {
	const own = ownAddresses();
	const forceRemote = process.env.VIEW_ONLY_ALL === "1";
	return {
		name: "view-only-for-remote",
		configureServer(server) {
			server.middlewares.use((req, res, next) => {
				const isOwner = !forceRemote && own.has(req.socket.remoteAddress ?? "");
				const isRead =
					req.method === "GET" ||
					req.method === "HEAD" ||
					req.method === "OPTIONS";
				if (!isOwner && !isRead && req.url?.startsWith("/api")) {
					res.statusCode = 403;
					res.setHeader("Content-Type", "application/json; charset=utf-8");
					res.end(
						JSON.stringify({
							detail: "읽기 전용입니다. 분석 실행은 서버 PC에서만 가능합니다.",
						}),
					);
					return;
				}
				next();
			});
		},
	};
}

// https://vite.dev/config/
export default defineConfig({
	plugins: [
		react(),
		babel({ presets: [reactCompilerPreset()] }),
		viewOnlyForRemote(),
	],
	server: {
		host: true, // 0.0.0.0 으로 열어 사내 다른 PC에서 접속 가능
		// 호스트명(예: http://D3171-DEV:5173)으로 접속할 때 필요. IP 주소 접속은 기본 허용.
		allowedHosts: [os.hostname(), os.hostname().toLowerCase()],
		// 백엔드(8000)는 이 PC 안에만 두고, 외부에는 5173 하나만 노출한다.
		proxy: {
			"/api": "http://127.0.0.1:8000",
			"/reports": "http://127.0.0.1:8000",
		},
	},
});
